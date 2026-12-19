"""QZ Tray request signing.

QZ Tray shows an "Allow / Block" popup for every unsigned (anonymous) request and
"Remember" does not work for those. When the page sends a certificate and every
request is signed with the matching private key, QZ trusts the site and the
"Remember this decision" choice sticks, so the popup stops.

Private key (PEM) comes from:
  - QZ_PRIVATE_KEY       PEM text (newlines may be written as \\n), or
  - QZ_PRIVATE_KEY_FILE  path to the .pem file
Neither set -> 503, and the page falls back to the old unsigned popup flow.
"""
import base64
import logging
import os

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from ..auth.session_auth import get_current_user_from_session
from ..models.user import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/qz", tags=["QZ Tray"])


class SignRequest(BaseModel):
    request: str


_cached_key = None


def _load_private_key():
    """Loaded key is cached; a failure is not, so fixing the env works without a stale None."""
    global _cached_key
    if _cached_key is None:
        _cached_key = _read_private_key()
    return _cached_key


def _read_private_key():
    pem = os.getenv("QZ_PRIVATE_KEY", "").strip().strip('"').strip("'")
    if pem:
        pem = pem.replace("\\n", "\n")
    else:
        path = os.getenv("QZ_PRIVATE_KEY_FILE", "").strip()
        if not path:
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                pem = f.read()
        except OSError:
            logger.error("QZ private key file not readable: %s", path)
            return None
    try:
        return serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    except Exception:
        logger.error("QZ private key could not be loaded (bad PEM)")
        return None


@router.post("/sign")
async def sign_qz_request(
    body: SignRequest,
    # Any logged-in user, any role (now or future): signing only lets QZ print, no data access
    current_user: User = Depends(get_current_user_from_session),
):
    key = _load_private_key()
    if key is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="QZ signing not configured")
    if len(body.request) > 100_000:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Request too large")
    signature = key.sign(body.request.encode("utf-8"), padding.PKCS1v15(), hashes.SHA512())
    return {"signature": base64.b64encode(signature).decode("ascii")}
