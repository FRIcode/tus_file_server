import asyncio
import base64
import logging
import os
import sys
import traceback
from pathlib import Path
from aiohttp.web_middlewares import Handler
from aiohttp import web, ClientSession, ClientError, ClientTimeout
from aiohttp.web_request import Request
from aiohttp.web_response import Response
from aiohttp_tus import setup_tus, constants, validators
import argparse
from aiohttp_tus.data import Resource
import jwt

# --host $HOST --port $PORT --url $URL_LOCATION --callback $UPLOAD_CALLBACK --dir $UPLOAD_DIRECTORY --gen-host $GEN_HOST --gen-scheme $GEN_SCHEME --client-max-size $CLIENT_MAX_SIZE
parser = argparse.ArgumentParser(description='aiohttp implementation of TUS file server')
parser.add_argument('--port', type=int, default=int(os.getenv('PORT', '9000')))
parser.add_argument('--client-max-size', type=int, default=int(os.getenv('CLIENT_MAX_SIZE', f'{110 * 1000 * 1000}')))
parser.add_argument('--preview-size', type=int, default=int(os.getenv('PREVIEW_SIZE', f'512')))
parser.add_argument('--preview-large-size', type=int, default=int(os.getenv('PREVIEW_LARGE_SIZE', f'1920')))
parser.add_argument('--host', type=str, default=os.getenv('HOST', 'localhost'))
parser.add_argument('--url', type=str, default=os.getenv('URL_LOCATION', '/tus/'))
parser.add_argument(
    '--callback', type=str,
    default=os.getenv('UPLOAD_CALLBACK', 'http://localhost:8000/upload/callback/')
)
parser.add_argument(
    '--secret', type=str, default=os.getenv('SECRET_KEY'),
    help='Secret key for JWT, shared with backend'
)
parser.add_argument(
    '--secret-path', type=str, default=os.getenv('SECRET_KEY_PATH'),
    help='Path to the file containing the secret key for JWT, shared with backend'
)
parser.add_argument('--secret-key-algorithm', type=str, default=os.getenv('SECRET_KEY_ALGORITHM', 'HS256'))
parser.add_argument('--dir', type=str, default=os.getenv('UPLOAD_DIRECTORY'))
parser.add_argument('--gen-scheme', type=str, default=os.getenv('GEN_SCHEME'))
parser.add_argument('--gen-host', type=str, default=os.getenv('GEN_HOST'))
parser.add_argument('--include-hash', type=str, default=os.getenv('INCLUDE_HASH', '0'))
args = parser.parse_args()
assert args.secret or args.secret_path, 'SECRET_KEY or SECRET_KEY_PATH is required'
assert args.dir, 'UPLOAD_DIRECTORY is required'
args.dir = Path(args.dir)
args.include_hash = args.include_hash == '1'

if args.secret_path:
    with open(args.secret_path, 'r', encoding='utf-8') as f:
        args.secret = f.read()


def parse_metadata(metadata: str):
    metadata = {v.split(' ')[0]: base64.b64decode(v.split(' ')[1]).decode('utf-8') for v in metadata.split(',')}
    jwt_metadata = jwt.decode(metadata['jwt'], args.secret, algorithms=[args.secret_key_algorithm])
    assert jwt_metadata['filename'] == metadata['filename']
    assert set(metadata.keys()) == {'filename', 'jwt'}
    return jwt_metadata


def _remove_partial(path: str):
    """Delete a half-written thumbnail so a killed/failed render never leaves a
    corrupt file for the frontend to display."""
    try:
        os.remove(path)
    except OSError:
        pass


async def make_thumbnail(src: str, dst: str, size: int) -> bool:
    """Render a thumbnail of *src* into *dst*, fitting within *size* px.

    The render runs in a short-lived worker subprocess (``thumbnailer.py``) so it
    can be hard-killed after ``THUMBNAIL_TIMEOUT_S``. That is the whole point: the
    old code ran the render inline in the event loop with no time bound, so a
    single huge PDF that took minutes in libvips froze the server and every other
    user's upload timed out. Now a pathological input costs at most the timeout
    and is invisible to everyone else. Returns True iff a thumbnail was produced.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, THUMBNAILER, src, dst, str(size),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as e:
        logger.warning('could not start thumbnail worker: %s', e)
        return False

    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=THUMBNAIL_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning('thumbnail timed out after %ss and was killed (src=%s)',
                       THUMBNAIL_TIMEOUT_S, src)
        _remove_partial(dst)
        return False

    if proc.returncode != 0:
        logger.info('thumbnail worker failed (rc=%s, src=%s): %s',
                    proc.returncode, src, (stderr or b'')[:200].decode('utf-8', 'replace'))
        _remove_partial(dst)
        return False
    return True


async def compute_cksum(src: str):
    """Run cksum in a subprocess so hashing a large file never blocks the loop."""
    proc = await asyncio.create_subprocess_exec(
        'cksum', src,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    if proc.returncode == 0 and out:
        return out.decode('utf-8').split(' ')[0]
    return None


def fsync_file_and_dir(path: str):
    """Make the uploaded file durable before we report the upload as complete.

    The backing store (CephFS) can ack/return while the just-written data is
    still only in the client cache, so a downstream reader gets a truncated
    file. fsync the file's data and its parent directory entry so that
    "upload done" — the callback and the client's final response — actually
    means "durably written".
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    dir_fd = os.open(os.path.dirname(path) or '.', os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


async def on_upload_done(request: web.Request, resource: Resource, path: Path):
    metadata = parse_metadata(resource.metadata_header)

    path = str(path)
    if 'path' in metadata:
        destination = args.dir / metadata.get('path')
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination = str(destination)
        os.rename(path, destination)
        path = destination

    # Durability barrier: flush the final file (and its directory entry) before
    # the completion callback / response, so consumers never see a partial file.
    fsync_file_and_dir(path)

    has_thumbnail = True
    for key, size in (('preview', args.preview_size), ('preview-large', args.preview_large_size)):
        if key not in metadata:
            continue
        out = args.dir / metadata.get(key)
        out.parent.mkdir(parents=True, exist_ok=True)
        if not await make_thumbnail(path, str(out), size):
            has_thumbnail = False

    if args.include_hash:
        file_hash = await compute_cksum(path)
        if file_hash is not None:
            metadata['hash'] = file_hash
    ok = await call_callback(metadata, has_thumbnail)
    if not ok and REQUIRE_CALLBACK:
        # Fail the completion so the client never treats the upload as finished
        # when the backend was never notified. The tus library has already removed
        # the resource, and the final PATCH now returns 502, so the client
        # (worker/frontend) sees the upload fail and does not attach the file. The
        # bytes remain an unreferenced upload that the backend's incomplete-upload
        # cleanup reclaims — never a stranded file a live project points at.
        raise web.HTTPBadGateway(text='upload completion callback failed; upload not finalized')


async def call_callback(metadata, has_thumbnail=True):
    """Notify the backend that an upload finished. This is the ONLY signal that
    clears the backend's upload_task marker; if it never lands, the backend keeps
    treating the file as an incomplete upload and eventually reclaims it. So this
    must NOT fail silently: retry with backoff, and log loudly when it gives up.
    Returns True if the backend acknowledged (or no callback is configured), False
    if a configured callback could not be delivered.
    """
    if not args.callback:
        return True
    payload = {**metadata, 'has_thumbnail': 'true' if has_thumbnail else 'false'}
    slot = metadata.get('slot')
    last_error = None
    for attempt in range(1, CALLBACK_RETRIES + 1):
        try:
            async with ClientSession(timeout=CALLBACK_TIMEOUT) as session:
                async with session.post(args.callback, data=payload) as resp:
                    if resp.status == 200:
                        if attempt > 1:
                            logger.info('upload callback succeeded on attempt %d (slot=%s)', attempt, slot)
                        return True
                    last_error = f'HTTP {resp.status}'
                    body = (await resp.text())[:200]
                    logger.warning('upload callback to %s returned %s (attempt %d/%d, slot=%s): %s',
                                   args.callback, resp.status, attempt, CALLBACK_RETRIES, slot, body)
        except (ClientError, asyncio.TimeoutError) as e:
            last_error = f'{type(e).__name__}: {e}'
            logger.warning('upload callback to %s failed (attempt %d/%d, slot=%s): %s',
                           args.callback, attempt, CALLBACK_RETRIES, slot, last_error)
        if attempt < CALLBACK_RETRIES:
            await asyncio.sleep(CALLBACK_BACKOFF_S * attempt)
    logger.error('upload callback to %s GAVE UP after %d attempts (%s); backend will not clear '
                 'upload_task for slot=%s and may later reclaim the file',
                 args.callback, CALLBACK_RETRIES, last_error, slot)
    return False


def request_decorator(handler: Handler):
    async def _handler(request: Request):
        if request.method == 'POST' and constants.HEADER_UPLOAD_METADATA in request.headers:
            try:
                parse_metadata(request.headers[constants.HEADER_UPLOAD_METADATA])
            except (jwt.ExpiredSignatureError, ValueError):
                # If the token has expired, return an error response
                return Response(status=403, text="Token has expired")
            except jwt.InvalidTokenError:
                # If the token is invalid, return an error response
                return Response(status=403, text="Invalid token")

        request = request.clone(
            scheme=request.headers.get('X-Tus-Scheme') or args.gen_scheme or request.scheme,
            host=request.headers.get('X-Tus-Host') or args.gen_host or request.host,
        )

        try:
            return await handler(request)
        except web.HTTPClientError as e:
            traceback.print_exc()
            if request.method == 'HEAD' and constants.HEADER_UPLOAD_METADATA in request.headers:
                await call_callback(parse_metadata(request.headers[constants.HEADER_UPLOAD_METADATA]))
            raise e

    return _handler


logging.basicConfig(
    level=os.getenv('LOG_LEVEL', 'INFO'),
    format='%(asctime)s %(levelname)s %(name)s %(message)s',
)
logger = logging.getLogger('tus')

# Thumbnail rendering runs in a worker subprocess (thumbnailer.py) that is killed
# if it exceeds this budget, so no single upload can freeze the server. Keep it
# small: a thumbnail should take well under a second; the default only exists to
# bound the pathological case.
THUMBNAIL_TIMEOUT_S = float(os.getenv('THUMBNAIL_TIMEOUT_S', '10'))
THUMBNAILER = str(Path(__file__).resolve().with_name('thumbnailer.py'))

# The completion callback is the only thing that clears the backend's
# upload_task marker, so deliver it best-effort-but-loud: bounded timeout,
# a few retries with linear backoff, and an error log if it still fails.
CALLBACK_TIMEOUT = ClientTimeout(total=int(os.getenv('CALLBACK_TIMEOUT_S', '30')))
CALLBACK_RETRIES = int(os.getenv('CALLBACK_RETRIES', '5'))
CALLBACK_BACKOFF_S = float(os.getenv('CALLBACK_BACKOFF_S', '2'))
# Fail the upload (502) when a configured completion callback can't be delivered,
# so a finished upload is never reported as complete without the backend knowing.
REQUIRE_CALLBACK = os.getenv('REQUIRE_CALLBACK', '1').lower() not in ('0', 'false', 'no')

app = setup_tus(
    web.Application(
        client_max_size=args.client_max_size,
    ),
    upload_path=args.dir,
    upload_url=args.url,
    on_upload_done=on_upload_done,
    decorator=request_decorator
)

if __name__ == '__main__':
    web.run_app(app, host=args.host, port=args.port)
