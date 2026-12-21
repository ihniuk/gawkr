import asyncio
import base64
import json
import re
import time
import uuid
from typing import Optional, List, Dict, Any
from contextlib import asynccontextmanager
from pathlib import Path
from pydantic import BaseModel
from fastapi import FastAPI, Depends, HTTPException, status, Query, WebSocket, WebSocketDisconnect, UploadFile, File, Request
from fastapi.responses import StreamingResponse, Response, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

import app.storage as storage
from app.config import SNAPSHOTS_DIR, RECORDINGS_DIR, resolve_cors_origins
from app.models import (
    UserLogin, UserResponse, UserCreate, UserPasswordReset, UserPasswordChange, UserRoleUpdate, UserItem,
    TOTPSetupResponse, TOTPEnableRequest, TOTPEnableResponse, TOTPDisableRequest, TwoFactorLoginRequest,
    CameraModel, CameraCreate, CameraUpdate,
    CredentialVerifyRequest, CredentialVerifyResponse, SystemSettings, AIVisionConfig,
    AIMemoryConfig, AIMemoryItem,
    TestStreamRequest, TestStreamResponse, TimelapseStartRequest, BlockIpRequest
)
from app.auth import (
    authenticate_user, create_access_token, decode_access_token, get_current_user, require_admin,
    verify_ha_integration_auth, hash_password, extract_client_ip,
    create_stream_ticket, verify_stream_ticket,
    create_2fa_challenge_token, verify_2fa_challenge_token,
    generate_totp_secret, generate_totp_qr_data_url, verify_totp_code,
    generate_backup_codes, verify_and_consume_backup_code,
    list_users, add_new_user, reset_user_password, update_user_role, delete_user
)
from app.discovery import discover_network_cameras, verify_camera_credentials, _test_rtsp_stream_cv2
from app.camera_manager import camera_manager
from app.notifications import notification_manager
from app.storage import (
    load_recent_events_from_db, delete_event_from_db,
    get_system_settings, save_system_settings, get_storage_disk_stats,
    record_login_audit, get_login_audit_logs, clear_login_audit_logs,
    is_ip_blocked, record_login_failure, reset_ip_failures, get_blocked_ips, unblock_ip, manually_block_ip
)
from app.ai_vision import test_ai_vision_connection, extract_memory_profile_from_snapshot
from app.notification_dispatchers import (
    send_telegram_alert, send_discord_alert, send_slack_alert, send_pushover_alert
)
from app.hardware import detect_hardware_capabilities
from app.logger import setup_app_logging, get_system_logs, clear_system_logs, logger

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize unified system logging & log database
    setup_app_logging()
    logger.info("Gawkr AI-NVR Server starting up...", component="system")

    # Startup: Initialize camera manager with the active event loop
    loop = asyncio.get_running_loop()
    camera_manager.initialize(loop)

    from app.mqtt_client import mqtt_service
    try:
        startup_settings = get_system_settings()
        if startup_settings.notifications.mqtt.enabled and startup_settings.notifications.mqtt.ha_discovery:
            mqtt_service.sync_all_cameras(camera_manager.get_all(), startup_settings.notifications.mqtt)
    except Exception as e:
        logger.warning(f"Initial Home Assistant MQTT sync skipped: {e}", component="system")

    # Pre-warm disk stats and hardware capabilities caches in background for instant UI response
    from app.storage import get_storage_disk_stats
    from app.hardware import detect_hardware_capabilities
    from app.incident_correlator import backfill_all_incidents
    asyncio.create_task(asyncio.to_thread(get_storage_disk_stats))
    asyncio.create_task(asyncio.to_thread(detect_hardware_capabilities))
    asyncio.create_task(asyncio.to_thread(backfill_all_incidents))
    
    # Background task for periodic telemetry broadcast & Home Assistant MQTT snapshot push
    last_mqtt_snap_push = 0.0
    async def telemetry_loop():
        nonlocal last_mqtt_snap_push
        while True:
            await asyncio.sleep(2.0)
            now = time.time()
            mqtt_cfg = None
            should_push_mqtt = False
            try:
                mqtt_cfg = get_system_settings().notifications.mqtt
                interval = max(1, int(getattr(mqtt_cfg, "snapshot_interval_seconds", 5)))
                if mqtt_cfg.enabled and (mqtt_cfg.broker_url or mqtt_cfg.broker_host) and (now - last_mqtt_snap_push >= interval):
                    should_push_mqtt = True
                    last_mqtt_snap_push = now
            except Exception:
                pass

            for cam in camera_manager.get_all():
                worker = camera_manager.get_worker(cam.id)
                if worker:
                    telem = worker.get_telemetry()
                    await notification_manager.send_telemetry_update(telem.model_dump())
                    if should_push_mqtt and mqtt_cfg:
                        jpeg = worker.get_latest_jpeg() if getattr(mqtt_cfg, "publish_live_snapshots", True) else None
                        await asyncio.to_thread(
                            mqtt_service.publish_camera_state,
                            cam.id,
                            cam.is_online,
                            telem.fps,
                            getattr(cam.settings, "ai_enabled", True),
                            jpeg,
                            mqtt_cfg,
                        )
    
    async def storage_retention_loop():
        from app.storage import purge_expired_storage
        while True:
            try:
                purge_expired_storage()
            except Exception as e:
                logger.error(f"Storage retention worker error: {e}", component="storage")
            await asyncio.sleep(1800) # Check every 30 minutes

    async def ai_vision_health_loop():
        from app.ai_vision import probe_and_heal_ollama
        was_online = None
        while True:
            try:
                settings = get_system_settings()
                if settings.ai_vision.enabled and settings.ai_vision.provider == "ollama":
                    status = await asyncio.to_thread(probe_and_heal_ollama, settings.ai_vision, False)
                    is_online = status.get("success", False)
                    if was_online is False and is_online:
                        logger.info(
                            f"AI Vision Self-Heal: Local Ollama link recovered at {status.get('endpoint')} using model '{status.get('active_model')}'",
                            component="ai_vision"
                        )
                    elif was_online is True and not is_online:
                        logger.warning(
                            "AI Vision Alert: Local Ollama service is unreachable. Automatic neural failover active.",
                            component="ai_vision"
                        )
                    was_online = is_online
            except Exception as e:
                logger.error(f"AI Vision health check error: {e}", component="ai_vision")
            await asyncio.sleep(45)
    
    task = asyncio.create_task(telemetry_loop())
    storage_task = asyncio.create_task(storage_retention_loop())
    ai_vision_task = asyncio.create_task(ai_vision_health_loop())
    yield
    # Shutdown
    logger.info("Gawkr AI-NVR Server shutting down...", component="system")
    task.cancel()
    storage_task.cancel()
    ai_vision_task.cancel()
    mqtt_service.shutdown()
    camera_manager.shutdown()

app = FastAPI(title="Gawkr AI-NVR Server", version="1.0.0", lifespan=lifespan)

# Lightweight pure-ASGI middleware to inject security headers without buffering StreamingResponse/FileResponse
class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                defaults = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"SAMEORIGIN"),
                    (b"referrer-policy", b"strict-origin-when-cross-origin"),
                    (b"strict-transport-security", b"max-age=31536000; includeSubDomains"),
                ]
                for k, v in defaults:
                    if k not in existing:
                        headers.append((k, v))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)

app.add_middleware(SecurityHeadersMiddleware)

# Tightened CORS restricted from * to configured hostnames (e.g. https://cams.ihni.uk) & local origins
cors_origins = resolve_cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_origin_regex=r"^https?://(cams\.ihni\.uk|localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ----------------- AUTHENTICATION -----------------

@app.post("/api/auth/login", response_model=UserResponse)
async def login(credentials: UserLogin, request: Request):
    client_ip = extract_client_ip(request)
    user_agent = request.headers.get("user-agent", "Unknown")

    # 1. Enforce automatic brute-force lockout (blocks external IPs after 5 failed logins)
    if is_ip_blocked(client_ip):
        record_login_audit(credentials.username, client_ip, user_agent, "BLOCKED", "IP blocked due to repeated failed logins")
        logger.warning(f"Rejected login attempt from blocked IP {client_ip} for username '{credentials.username}'", component="auth")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access Denied: Your IP address ({client_ip}) is currently blocked due to repeated failed login attempts. An administrator can unblock it from the Control Panel."
        )

    user = authenticate_user(credentials.username, credentials.password)
    if not user:
        now_blocked = record_login_failure(client_ip, max_failures=5)
        reason = "Incorrect username or password" + (" (IP blocked after 5 failures)" if now_blocked else "")
        status_label = "BLOCKED" if now_blocked else "FAILED"
        record_login_audit(credentials.username, client_ip, user_agent, status_label, reason)
        logger.warning(f"Failed login attempt for '{credentials.username}' from {client_ip} (blocked={now_blocked})", component="auth")
        if now_blocked:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Security Alert: Your IP address ({client_ip}) has been blocked after 5 failed login attempts. An administrator can unblock it from the Control Panel."
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password. Please verify your credentials and try again."
        )

    # 2. Check if user has Two-Factor Authentication enabled
    if user.get("is_totp_enabled"):
        challenge_token = create_2fa_challenge_token(user["username"], user["role"])
        logger.info(f"Two-factor challenge issued for user '{credentials.username}' from {client_ip}", component="auth")
        return UserResponse(
            username=user["username"],
            role=user["role"],
            token=None,
            require_2fa=True,
            challenge_token=challenge_token
        )

    # 3. On successful single-factor authentication, reset failed attempts counter
    reset_ip_failures(client_ip)
    record_login_audit(credentials.username, client_ip, user_agent, "SUCCESS")
    logger.info(f"Successful login for user '{credentials.username}' from {client_ip}", component="auth")
    token = create_access_token({"sub": user["username"], "role": user["role"]})
    return UserResponse(
        username=user["username"],
        role=user["role"],
        token=token,
        require_2fa=False
    )

@app.post("/api/auth/2fa/verify-login", response_model=UserResponse)
async def verify_two_factor_login(payload: TwoFactorLoginRequest, request: Request):
    """Completes login authentication by verifying a 6-digit TOTP code or emergency backup code."""
    client_ip = extract_client_ip(request)
    user_agent = request.headers.get("user-agent", "Unknown")

    if is_ip_blocked(client_ip):
        record_login_audit("unknown", client_ip, user_agent, "BLOCKED", "IP blocked due to repeated failed logins")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access Denied: Your IP address ({client_ip}) is currently blocked."
        )

    challenge_data = verify_2fa_challenge_token(payload.challenge_token)
    if not challenge_data:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Two-factor session has expired or is invalid. Please sign in again."
        )

    username = challenge_data.get("sub")
    user = storage.get_user_by_username(username)
    if not user or not user.get("is_totp_enabled"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Two-factor authentication is not active for this account."
        )

    code = payload.code.strip()
    is_valid_totp = verify_totp_code(user.get("totp_secret", ""), code)
    is_valid_backup = False if is_valid_totp else verify_and_consume_backup_code(username, code)

    if not is_valid_totp and not is_valid_backup:
        now_blocked = record_login_failure(client_ip, max_failures=5)
        status_label = "BLOCKED" if now_blocked else "FAILED"
        reason = "Incorrect 2FA authenticator code" + (" (IP blocked after 5 failures)" if now_blocked else "")
        record_login_audit(username, client_ip, user_agent, status_label, reason)
        logger.warning(f"Failed 2FA code attempt for '{username}' from {client_ip} (blocked={now_blocked})", component="auth")
        if now_blocked:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Security Alert: Your IP address ({client_ip}) has been blocked after 5 failed verification attempts."
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication code. Please check your authenticator app and try again."
        )

    # 2FA Success!
    reset_ip_failures(client_ip)
    success_reason = "2FA TOTP Verified" if is_valid_totp else "2FA Backup Code Verified"
    record_login_audit(username, client_ip, user_agent, "SUCCESS", success_reason)
    logger.info(f"Successful 2FA authentication for user '{username}' from {client_ip} ({success_reason})", component="auth")
    token = create_access_token({"sub": user["username"], "role": user["role"]})
    return UserResponse(
        username=user["username"],
        role=user["role"],
        token=token,
        require_2fa=False
    )

@app.get("/api/auth/2fa/status")
async def get_two_factor_status(user: dict = Depends(get_current_user)):
    """Returns 2FA status and remaining backup recovery codes count."""
    user_data = storage.get_user_by_username(user["username"])
    if not user_data:
        raise HTTPException(status_code=404, detail="User not found")
    backup_codes_left = 0
    if user_data.get("backup_codes"):
        try:
            backup_codes_left = len(json.loads(user_data["backup_codes"]))
        except Exception:
            backup_codes_left = 0
    return {
        "username": user["username"],
        "is_totp_enabled": user_data.get("is_totp_enabled", False),
        "backup_codes_count": backup_codes_left
    }

@app.post("/api/auth/2fa/setup", response_model=TOTPSetupResponse)
async def setup_two_factor(user: dict = Depends(get_current_user)):
    """Generates a new TOTP secret and QR code for scanning in an authenticator app."""
    secret = generate_totp_secret()
    otpauth_url, qr_data_url = generate_totp_qr_data_url(user["username"], secret, issuer_name="Gawkr NVR")
    return TOTPSetupResponse(
        secret=secret,
        qr_code_data_url=qr_data_url,
        otpauth_url=otpauth_url
    )

@app.post("/api/auth/2fa/enable", response_model=TOTPEnableResponse)
async def enable_two_factor(payload: TOTPEnableRequest, user: dict = Depends(get_current_user)):
    """Confirms initial 6-digit code pairing and enables 2FA with emergency backup recovery codes."""
    if not verify_totp_code(payload.secret, payload.code):
        raise HTTPException(
            status_code=400,
            detail="Invalid 6-digit verification code. Please confirm the time on your authenticator device and try again."
        )
    plain_codes, hashed_codes = generate_backup_codes(count=8)
    storage.enable_user_totp(user["username"], payload.secret, json.dumps(hashed_codes))
    logger.info(f"Two-factor authentication enabled for user '{user['username']}'", component="auth")
    return TOTPEnableResponse(
        status="success",
        message="Two-Factor Authentication is now actively protecting your account.",
        backup_codes=plain_codes
    )

@app.post("/api/auth/2fa/disable")
async def disable_two_factor(payload: TOTPDisableRequest, user: dict = Depends(get_current_user)):
    """Disables 2FA after password confirmation."""
    user_data = storage.get_user_by_username(user["username"])
    if not user_data or user_data["password_hash"] != hash_password(payload.password):
        raise HTTPException(status_code=401, detail="Incorrect password. 2FA cannot be disabled.")
    storage.disable_user_totp(user["username"])
    logger.info(f"Two-factor authentication disabled by user '{user['username']}'", component="auth")
    return {"status": "disabled", "message": "Two-factor authentication has been disabled."}

@app.put("/api/users/{username}/reset-2fa")
async def admin_reset_two_factor(username: str, user: dict = Depends(require_admin)):
    """Administrator emergency override to reset 2FA for a locked-out user."""
    target_user = storage.get_user_by_username(username)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    storage.disable_user_totp(username)
    logger.warning(f"Admin '{user['username']}' reset 2FA for user '{username}'", component="auth")
    return {"status": "reset", "message": f"2FA has been disabled for user '{username}'."}

@app.post("/api/auth/change-password")
async def self_service_change_password(payload: UserPasswordChange):
    """Verifies existing credentials and updates the password."""
    user = authenticate_user(payload.username, payload.current_password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current username or password incorrect"
        )
    return reset_user_password(payload.username, payload.new_password)

@app.get("/api/auth/me")
async def get_me(user: dict = Depends(get_current_user)):
    return {"username": user["username"], "role": user["role"]}

@app.get("/api/auth/stream-ticket/{camera_id}")
async def get_stream_ticket(camera_id: str, user: dict = Depends(get_current_user)):
    """Generates an ephemeral, signed stream ticket for zero-unauthorized-access video feeds."""
    ticket = create_stream_ticket(camera_id, user["username"])
    return {"ticket": ticket, "camera_id": camera_id}

# ----------------- USER MANAGEMENT -----------------

@app.get("/api/users", response_model=list[UserItem])
async def get_users_list(user: dict = Depends(get_current_user)):
    """Lists all registered system users."""
    return list_users()

@app.post("/api/users")
async def create_new_user_account(user_in: UserCreate, user: dict = Depends(require_admin)):
    """Creates a new user account with specified role (Admin only)."""
    return add_new_user(user_in.username, user_in.password, user_in.role)

@app.put("/api/users/{username}/password")
async def update_password(username: str, pwd_in: UserPasswordReset, user: dict = Depends(get_current_user)):
    """Resets password for an account (Admin can reset any user; viewers can reset their own)."""
    if user["role"] != "admin" and user["username"] != username:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are only permitted to reset your own password"
        )
    return reset_user_password(username, pwd_in.password)

@app.put("/api/users/{username}/role")
async def change_role(username: str, role_in: UserRoleUpdate, user: dict = Depends(require_admin)):
    """Updates user authorization role (Admin only)."""
    return update_user_role(username, role_in.role, user["username"])

@app.delete("/api/users/{username}")
async def remove_user_account(username: str, user: dict = Depends(require_admin)):
    """Deletes a user account (Admin only, cannot delete self or last admin)."""
    return delete_user(username, user["username"])

# ----------------- CAMERAS -----------------

@app.get("/api/cameras")
async def list_cameras(user: dict = Depends(get_current_user)):
    cams = camera_manager.get_all()
    # Mask passwords before sending to frontend
    res = []
    for c in cams:
        d = c.model_dump()
        d["password"] = "••••••••" if d["password"] else ""
        res.append(d)
    return res

@app.post("/api/cameras", response_model=CameraModel)
async def create_camera(cam: CameraCreate, user: dict = Depends(require_admin)):
    return camera_manager.add(cam)

@app.get("/api/cameras/{camera_id}")
async def get_camera(camera_id: str, user: dict = Depends(get_current_user)):
    cam = camera_manager.get(camera_id)
    if not cam:
        raise HTTPException(status_code=404, detail="Camera not found")
    d = cam.model_dump()
    d["password"] = "••••••••" if d["password"] else ""
    return d

@app.put("/api/cameras/{camera_id}")
async def update_camera(camera_id: str, update: CameraUpdate, user: dict = Depends(require_admin)):
    cam = camera_manager.update(camera_id, update)
    if not cam:
        raise HTTPException(status_code=404, detail="Camera not found")
    return cam

@app.delete("/api/cameras/{camera_id}")
async def delete_camera(camera_id: str, user: dict = Depends(require_admin)):
    success = camera_manager.delete(camera_id)
    if not success:
        raise HTTPException(status_code=404, detail="Camera not found")
    return {"status": "deleted", "camera_id": camera_id}

@app.post("/api/cameras/{camera_id}/restart")
async def restart_camera(camera_id: str, user: dict = Depends(require_admin)):
    camera_manager.restart_worker(camera_id)
    return {"status": "restarted", "camera_id": camera_id}

@app.get("/api/cameras/{camera_id}/telemetry")
async def get_camera_telemetry(camera_id: str, user: dict = Depends(get_current_user)):
    worker = camera_manager.get_worker(camera_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Camera stream not found")
    return worker.get_telemetry()

@app.post("/api/cameras/{camera_id}/timelapse/start")
async def start_camera_timelapse(camera_id: str, req: Optional[TimelapseStartRequest] = None, user: dict = Depends(require_admin)):
    """Starts a background time-lapse frame capture session for the specified camera."""
    worker = camera_manager.get_worker(camera_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Camera stream not found")
    cam_settings = getattr(worker.camera, 'settings', None)
    interval = req.interval_seconds if (req and req.interval_seconds is not None) else getattr(cam_settings, 'timelapse_interval_seconds', 10.0)
    fps = req.output_fps if (req and req.output_fps is not None) else getattr(cam_settings, 'timelapse_output_fps', 30)
    dur = req.duration_minutes if (req and req.duration_minutes is not None) else getattr(cam_settings, 'timelapse_duration_minutes', 0)
    title = (req.title if req else "") or ""
    return worker.start_timelapse(
        interval_seconds=interval,
        output_fps=fps,
        duration_minutes=dur,
        title=title
    )

@app.post("/api/cameras/{camera_id}/timelapse/stop")
async def stop_camera_timelapse(camera_id: str, compile: bool = Query(True), user: dict = Depends(require_admin)):
    """Stops active time-lapse capture and compiles frames into an MP4 clip (unless compile=false)."""
    worker = camera_manager.get_worker(camera_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Camera stream not found")
    return worker.stop_timelapse(compile_video=compile)

@app.get("/api/cameras/{camera_id}/timelapse/status")
async def get_camera_timelapse_status(camera_id: str, user: dict = Depends(get_current_user)):
    """Returns current time-lapse capture session metrics for the camera."""
    worker = camera_manager.get_worker(camera_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Camera stream not found")
    return worker.get_timelapse_status()

# ----------------- VIDEO STREAMING & SNAPSHOTS -----------------

@app.get("/api/cameras/{camera_id}/stream")
async def get_camera_stream(camera_id: str, request: Request, ticket: str = Query(...)):
    """
    High-speed, low-latency multipart/x-mixed-replace JPEG video stream.
    Protected by signed stream tickets against unauthorized viewing.
    """
    if not verify_stream_ticket(ticket, camera_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Invalid or expired stream ticket"
        )
    
    worker = camera_manager.get_worker(camera_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Camera stream inactive")

    async def frame_generator():
        last_frame_ref = None
        while True:
            if await request.is_disconnected():
                break
            jpeg = worker.get_latest_jpeg()
            if jpeg is not None and jpeg is not last_frame_ref:
                last_frame_ref = jpeg
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
                )
                await asyncio.sleep(0.015)
            else:
                await asyncio.sleep(0.015)

    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "X-Accel-Buffering": "no"
        }
    )

@app.get("/api/cameras/{camera_id}/snapshot")
async def capture_snapshot(camera_id: str, user: dict = Depends(get_current_user)):
    """Captures a pristine, high-resolution snapshot frame directly from the main stream."""
    jpeg = camera_manager.take_snapshot(camera_id)
    if not jpeg:
        raise HTTPException(status_code=500, detail="Failed to capture snapshot frame")
    return Response(content=jpeg, media_type="image/jpeg")

@app.post("/api/cameras/{camera_id}/snapshot")
async def save_manual_camera_snapshot(camera_id: str, user: dict = Depends(get_current_user)):
    """Captures a pristine frame, saves to storage, and logs as a viewable event in timeline."""
    worker = camera_manager.get_worker(camera_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Camera not found or inactive")
    with worker.frame_lock:
        frame = worker.latest_frame.copy() if worker.latest_frame is not None else None
    if frame is None:
        raise HTTPException(status_code=503, detail="Camera feed inactive or no frames received yet")

    from app.storage import save_snapshot_image, save_event_to_db
    from app.models import DetectionEvent, DetectionObject
    event_id = str(uuid.uuid4())[:8]
    snap_url = save_snapshot_image(camera_id, frame, event_id)
    evt = DetectionEvent(
        id=event_id,
        camera_id=camera_id,
        camera_name=worker.camera.name,
        timestamp=time.time(),
        objects=[DetectionObject(label="snapshot", confidence=1.0, box=[0.0, 0.0, 0.0, 0.0])],
        snapshot_url=snap_url,
        video_clip_url=None,
        ai_description=f"Manual high-resolution snapshot captured from {worker.camera.name}.",
        threat_level="Safe"
    )
    save_event_to_db(evt)
    if worker.notification_callback:
        worker.notification_callback(evt)
    return {"status": "captured", "snapshot_url": snap_url, "event": evt.model_dump()}

ALLOWED_SNAPSHOT_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_RECORDING_EXTS = {".mp4", ".mkv", ".ts"}

@app.api_route("/api/snapshots/{filename}", methods=["GET", "HEAD"])
async def get_snapshot_file(filename: str):
    """Serves snapshot images with HTTP GET and HEAD support, path traversal defense, and format restriction."""
    clean_name = Path(filename).name
    if not clean_name or clean_name != filename or ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid snapshot filename")
    
    if not re.match(r"^[a-zA-Z0-9_\-\.]+$", clean_name):
        raise HTTPException(status_code=400, detail="Invalid characters in snapshot filename")
        
    ext = Path(clean_name).suffix.lower()
    if ext not in ALLOWED_SNAPSHOT_EXTS:
        raise HTTPException(status_code=400, detail=f"Disallowed snapshot file format: {ext}")
    
    from app.storage import resolve_storage_dir
    settings = get_system_settings()
    snap_dir = resolve_storage_dir(settings.storage.snapshots_dir, SNAPSHOTS_DIR).resolve()
    base_snap_dir = SNAPSHOTS_DIR.resolve()
    
    file_path = (snap_dir / clean_name).resolve()
    if not file_path.is_file() and snap_dir != base_snap_dir:
        file_path = (base_snap_dir / clean_name).resolve()

    # Enforce directory boundary isolation
    if not (file_path.is_relative_to(snap_dir) or file_path.is_relative_to(base_snap_dir)):
        raise HTTPException(status_code=403, detail="Access denied: path traversal restriction")
        
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Snapshot not found")
        
    media_type = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
    return FileResponse(
        str(file_path),
        media_type=media_type,
        headers={
            "Accept-Ranges": "bytes",
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff"
        }
    )

@app.api_route("/api/recordings/{filename}", methods=["GET", "HEAD"])
async def get_recording_file(filename: str):
    """Serves recorded H.264 MP4 clips with HTTP Range seeking support, HEAD validation, and directory containment."""
    clean_name = Path(filename).name
    if not clean_name or clean_name != filename or ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid recording filename")
        
    if not re.match(r"^[a-zA-Z0-9_\-\.]+$", clean_name):
        raise HTTPException(status_code=400, detail="Invalid characters in recording filename")
        
    ext = Path(clean_name).suffix.lower()
    if ext not in ALLOWED_RECORDING_EXTS:
        raise HTTPException(status_code=400, detail=f"Disallowed recording file format: {ext}")
        
    from app.storage import resolve_storage_dir
    settings = get_system_settings()
    rec_dir = resolve_storage_dir(settings.storage.recordings_dir, RECORDINGS_DIR).resolve()
    base_rec_dir = RECORDINGS_DIR.resolve()
    
    file_path = (rec_dir / clean_name).resolve()
    if not file_path.is_file() and rec_dir != base_rec_dir:
        file_path = (base_rec_dir / clean_name).resolve()

    # Enforce directory boundary isolation
    if not (file_path.is_relative_to(rec_dir) or file_path.is_relative_to(base_rec_dir)):
        raise HTTPException(status_code=403, detail="Access denied: path traversal restriction")
        
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Recording clip not found or still processing")
        
    return FileResponse(
        str(file_path),
        media_type="video/mp4",
        headers={
            "Accept-Ranges": "bytes",
            "Cache-Control": "public, max-age=3600",
            "X-Content-Type-Options": "nosniff"
        }
    )

@app.post("/api/cameras/{camera_id}/test-alert")
async def trigger_camera_test_alert(camera_id: str, user: dict = Depends(require_admin)):
    """Triggers an intentional confirmed AI event & video clip on-demand for testing."""
    worker = camera_manager.get_worker(camera_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Camera not found")
    evt = worker.trigger_manual_alert()
    return {"status": "triggered", "event": evt.model_dump() if evt else None}

# ----------------- DISCOVERY & CREDENTIAL VERIFICATION -----------------

@app.post("/api/discovery/scan")
async def scan_network_cameras(user: dict = Depends(require_admin)):
    """
    Point-and-click network camera scanner:
    Runs ONVIF WS-Discovery, SSDP and LAN sweeps.
    """
    devices = await discover_network_cameras()
    return {"count": len(devices), "devices": devices}

@app.post("/api/discovery/verify", response_model=CredentialVerifyResponse)
async def verify_credentials(req: CredentialVerifyRequest, user: dict = Depends(require_admin)):
    """
    Tests credentials against a camera, validates profiles, and auto-generates Main/Sub stream URLs.
    """
    return await verify_camera_credentials(
        ip=req.ip,
        onvif_port=req.onvif_port,
        rtsp_port=req.rtsp_port,
        username=req.username,
        password=req.password
    )

@app.post("/api/discovery/test-stream", response_model=TestStreamResponse)
async def test_stream(req: TestStreamRequest, user: dict = Depends(require_admin)):
    """
    Tests an individual RTSP stream URL by opening and decoding frames with FFmpeg/CV2.
    """
    is_ok, res, fps = await asyncio.to_thread(_test_rtsp_stream_cv2, req.rtsp_url, 2)
    if is_ok:
        return TestStreamResponse(
            success=True,
            message=f"Stream online and delivering video ({res} @ {fps:.1f} FPS)!",
            resolution=res,
            fps=fps
        )
    return TestStreamResponse(
        success=False,
        message="Could not decode stream. Verify stream URL, port 554, or credentials."
    )

# ----------------- EVENTS -----------------

@app.get("/api/events")
async def get_events(
    limit: int = 500,
    camera_id: str = None,
    start_time: float = None,
    end_time: float = None,
    user: dict = Depends(get_current_user)
):
    return load_recent_events_from_db(
        limit=min(limit, 2500),
        camera_id=camera_id,
        start_time=start_time,
        end_time=end_time
    )

@app.delete("/api/events/{event_id}")
async def delete_event(event_id: str, user: dict = Depends(require_admin)):
    delete_event_from_db(event_id)
    return {"status": "deleted", "id": event_id}

# ----------------- NATURAL LANGUAGE EVENT SEARCH (FEATURE 1) -----------------

@app.get("/api/search/events")
async def natural_event_search(
    q: str = Query(..., description="Natural language search query"),
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(get_current_user)
):
    """Executes a natural language clip search using SQLite FTS5 index and temporal heuristics."""
    from app.search import execute_natural_search
    return execute_natural_search(query=q, limit=limit)

# ----------------- MULTI-CAMERA INCIDENT STITCHING (FEATURE 2) -----------------

@app.get("/api/incidents")
async def get_incidents(
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(get_current_user)
):
    """Returns cross-camera incidents and unified subject journeys."""
    from app.storage import load_recent_incidents_from_db
    from app.incident_correlator import backfill_all_incidents
    incidents = load_recent_incidents_from_db(limit=limit)
    if not incidents:
        # Auto-backfill on first access if empty
        await asyncio.to_thread(backfill_all_incidents)
        incidents = load_recent_incidents_from_db(limit=limit)
    return incidents

@app.get("/api/incidents/{incident_id}")
async def get_incident(incident_id: str, user: dict = Depends(get_current_user)):
    """Returns a single incident with full details and sequential event IDs."""
    from app.storage import get_incident_by_id
    inc = get_incident_by_id(incident_id)
    if not inc:
        raise HTTPException(status_code=404, detail="Incident not found")
    return inc

@app.post("/api/incidents/correlate")
async def correlate_incidents(user: dict = Depends(require_admin)):
    """Triggers complete multi-camera incident correlation and backfill across historical events."""
    from app.incident_correlator import backfill_all_incidents
    count = await asyncio.to_thread(backfill_all_incidents)
    return {"status": "ok", "correlated_incidents": count}

@app.delete("/api/incidents/{incident_id}")
async def delete_incident(incident_id: str, user: dict = Depends(require_admin)):
    """Deletes an incident record."""
    from app.storage import delete_incident_from_db
    deleted = delete_incident_from_db(incident_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Incident not found")
    return {"status": "deleted", "id": incident_id}

# ----------------- ACTIVE DETERRENCE & SENTRY TRIGGERS (FEATURE 5) -----------------

@app.post("/api/deterrence/test")
async def trigger_test_deterrence(
    camera_name: str = Query("Perimeter Sentry Test", description="Camera name for simulation"),
    user: dict = Depends(require_admin)
):
    """Test-fires the active deterrence pipeline (MQTT lights, sirens, WebSocket alert)."""
    from app.deterrence import active_deterrence_manager
    res = active_deterrence_manager.trigger_test(camera_name=camera_name)
    return {"status": "triggered", "result": res}

@app.get("/api/deterrence/status")
async def get_deterrence_status(user: dict = Depends(get_current_user)):
    """Returns current active deterrence telemetry and trigger history."""
    from app.deterrence import active_deterrence_manager
    settings = get_system_settings()
    return {
        "enabled": settings.deterrence.enabled,
        "config": settings.deterrence.model_dump(),
        "last_trigger_time": active_deterrence_manager.last_trigger_time,
        "history": active_deterrence_manager.trigger_history
    }

# ----------------- SYSTEM SETTINGS & CONTROL PANEL -----------------

@app.get("/api/settings")
async def get_settings(refresh: bool = False, user: dict = Depends(get_current_user)):
    """Returns current system configuration and real-time storage disk usage statistics."""
    settings = get_system_settings()
    disk_stats = get_storage_disk_stats(force_refresh=refresh)
    return {
        "settings": settings.model_dump(),
        "disk_stats": disk_stats
    }

@app.get("/api/settings/hardware-capabilities")
async def get_hardware_capabilities(refresh: bool = False, user: dict = Depends(get_current_user)):
    """Detects CPU cores, NVIDIA GPU presence, Intel QuickSync availability, and active codec engines."""
    return detect_hardware_capabilities(force_refresh=refresh)

@app.put("/api/settings")
async def update_settings(new_settings: SystemSettings, user: dict = Depends(require_admin)):
    """Updates storage retention, AI vision credentials, and notification webhooks."""
    save_system_settings(new_settings)
    global_thresh = getattr(new_settings.detection, 'global_confidence_threshold', 0.50)
    for c in camera_manager.get_all():
        if getattr(c.settings, 'use_global_threshold', True):
            c.settings.confidence_threshold = global_thresh
            camera_manager.update(c.id, CameraUpdate(settings=c.settings))
    if new_settings.notifications.mqtt.enabled and new_settings.notifications.mqtt.ha_discovery:
        from app.mqtt_client import mqtt_service
        mqtt_service.sync_all_cameras(camera_manager.get_all(), new_settings.notifications.mqtt)
    return {
        "status": "updated",
        "settings": new_settings.model_dump(),
        "disk_stats": get_storage_disk_stats()
    }

@app.post("/api/settings/apply-global-threshold")
async def apply_global_threshold_to_all(user: dict = Depends(require_admin)):
    """Applies the current global detection threshold across all registered cameras."""
    settings = get_system_settings()
    global_thresh = getattr(settings.detection, 'global_confidence_threshold', 0.50)
    cams = camera_manager.get_all()
    updated_count = 0
    for c in cams:
        c.settings.confidence_threshold = global_thresh
        c.settings.use_global_threshold = True
        camera_manager.update(c.id, CameraUpdate(settings=c.settings))
        updated_count += 1
    return {
        "status": "applied",
        "threshold": global_thresh,
        "updated_cameras": updated_count
    }

@app.get("/api/settings/ai-memory")
async def get_ai_memory_settings(user: dict = Depends(get_current_user)):
    """Retrieves current AI recognition memory entities and configuration."""
    settings = get_system_settings()
    return settings.ai_memory.model_dump()

@app.put("/api/settings/ai-memory")
async def update_ai_memory_settings(memory_config: AIMemoryConfig, user: dict = Depends(require_admin)):
    """Updates AI recognition memory entities (couriers, residents, vehicles)."""
    settings = get_system_settings()
    settings.ai_memory = memory_config
    save_system_settings(settings)
    return {"status": "updated", "ai_memory": memory_config.model_dump()}

@app.post("/api/settings/ai-memory/reset-defaults")
async def reset_ai_memory_defaults(user: dict = Depends(require_admin)):
    """Restores default courier and visitor recognition templates."""
    settings = get_system_settings()
    settings.ai_memory = AIMemoryConfig()
    save_system_settings(settings)
    return {"status": "reset", "ai_memory": settings.ai_memory.model_dump()}

class ExtractCuesRequest(BaseModel):
    snapshot_path: Optional[str] = None
    image_base64: Optional[str] = None

@app.post("/api/settings/ai-memory/upload-image")
async def upload_ai_memory_image(file: UploadFile = File(...), user: dict = Depends(require_admin)):
    """Uploads an image file to serve as a visual reference snapshot in AI Memory."""
    ext = Path(file.filename or "snapshot.jpg").suffix.lower()
    if ext not in [".jpg", ".jpeg", ".png", ".webp"]:
        ext = ".jpg"
    filename = f"memory_ref_{uuid.uuid4().hex[:8]}{ext}"
    dest = SNAPSHOTS_DIR / filename
    content = await file.read()
    with open(dest, "wb") as f:
        f.write(content)
    return {
        "status": "uploaded",
        "snapshot_path": filename,
        "snapshot_url": f"/api/snapshots/{filename}"
    }

@app.post("/api/settings/ai-memory/extract-cues")
async def extract_ai_memory_cues(req: ExtractCuesRequest, user: dict = Depends(require_admin)):
    """Uses configured AI Vision to analyze a snapshot and automatically extract visual identifying cues, subject name, category, and threat bias."""
    settings = get_system_settings()
    img_input = None
    if req.image_base64:
        b64_data = req.image_base64.split(",")[-1]
        img_input = base64.b64decode(b64_data)
    elif req.snapshot_path:
        filename = Path(req.snapshot_path).name
        full_path = SNAPSHOTS_DIR / filename
        if not full_path.exists():
            raise HTTPException(status_code=404, detail="Snapshot file not found")
        img_input = full_path
    else:
        raise HTTPException(status_code=400, detail="Either snapshot_path or image_base64 is required")

    profile = extract_memory_profile_from_snapshot(img_input, settings.ai_vision)
    return profile

@app.get("/api/settings/ai-memory/recent-snapshots")
async def get_recent_memory_snapshots(limit: int = 30, user: dict = Depends(get_current_user)):
    """Returns recent snapshot files from camera events for visual memory picking."""
    events = load_recent_events_from_db(limit=limit)
    snapshots = []
    seen = set()
    for e in events:
        if e.snapshot_url and e.snapshot_url not in seen:
            seen.add(e.snapshot_url)
            snapshots.append({
                "snapshot_url": e.snapshot_url,
                "snapshot_path": Path(e.snapshot_url).name,
                "camera_name": e.camera_name,
                "timestamp": e.timestamp,
                "ai_description": e.ai_description or "",
                "threat_level": e.threat_level or "Safe"
            })
    return {"snapshots": snapshots}

@app.post("/api/settings/test-ai-vision")
async def test_ai_vision(config: AIVisionConfig, user: dict = Depends(require_admin)):
    """Generates a test frame and runs real-time natural language description via configured AI API."""
    result = await asyncio.to_thread(test_ai_vision_connection, config)
    return result

@app.get("/api/settings/ai-vision/status")
async def get_ai_vision_status_endpoint(user: dict = Depends(require_admin)):
    """Returns real-time connectivity, active endpoint, installed models, and health status for AI Vision."""
    from app.ai_vision import get_ai_vision_health_status, probe_and_heal_ollama
    settings = get_system_settings()
    if settings.ai_vision.provider == "ollama":
        probe_res = await asyncio.to_thread(probe_and_heal_ollama, settings.ai_vision, False)
        return probe_res
    return get_ai_vision_health_status(settings.ai_vision)

@app.post("/api/settings/ai-vision/heal")
async def heal_ai_vision_endpoint(user: dict = Depends(require_admin)):
    """Triggers immediate diagnostics and self-healing across candidate host endpoints and local models."""
    from app.ai_vision import probe_and_heal_ollama, test_ai_vision_connection
    settings = get_system_settings()
    heal_res = await asyncio.to_thread(probe_and_heal_ollama, settings.ai_vision, True)
    if heal_res.get("success"):
        test_res = await asyncio.to_thread(test_ai_vision_connection, settings.ai_vision)
        heal_res["verification_test"] = test_res
        logger.info(f"AI Vision self-heal succeeded: {heal_res.get('endpoint')} ({heal_res.get('active_model')})", component="ai_vision")
    else:
        logger.warning(f"AI Vision self-heal failed: {heal_res.get('error')}", component="ai_vision")
    return heal_res

@app.post("/api/settings/test-notification/{service}")
async def test_notification(service: str, payload: dict, user: dict = Depends(require_admin)):
    """Sends an immediate test alert to Telegram, Discord, Slack, or Pushover."""
    class DummyEvent:
        camera_name = "Test Camera (Driveway)"
        timestamp = time.time()
        threat_level = "Safe"
        ai_description = "Test alert from Gawkr AI-NVR Server. All notification channels operational!"
        objects = []
        
    try:
        if service == "telegram":
            bot_token = payload.get("bot_token")
            chat_id = payload.get("chat_id")
            if not bot_token or not chat_id:
                raise HTTPException(status_code=400, detail="Missing Bot Token or Chat ID")
            return send_telegram_alert(bot_token, chat_id, DummyEvent())

        elif service == "discord":
            webhook_url = payload.get("webhook_url")
            if not webhook_url:
                raise HTTPException(status_code=400, detail="Missing Discord Webhook URL")
            return send_discord_alert(webhook_url, DummyEvent())

        elif service == "slack":
            webhook_url = payload.get("webhook_url")
            if not webhook_url:
                raise HTTPException(status_code=400, detail="Missing Slack Webhook URL")
            return send_slack_alert(webhook_url, DummyEvent())

        elif service == "pushover":
            user_key = payload.get("user_key")
            api_token = payload.get("api_token")
            if not user_key or not api_token:
                raise HTTPException(status_code=400, detail="Missing Pushover User Key or API Token")
            return send_pushover_alert(user_key, api_token, DummyEvent())

        elif service == "mqtt":
            broker = payload.get("broker_url") or payload.get("broker_host")
            if not broker:
                raise HTTPException(status_code=400, detail="Missing MQTT Broker URL or Host (e.g. homeassistant.local:1883)")
            from app.mqtt_client import mqtt_service
            from app.models import MqttConfig
            cfg = MqttConfig(**payload)
            cfg.enabled = True
            cams = camera_manager.get_all()
            if cams:
                synced = mqtt_service.sync_all_cameras(cams, cfg)
                if synced == 0:
                    raise HTTPException(status_code=400, detail="Could not connect to MQTT broker with the provided credentials.")
                return {"success": True, "message": f"MQTT connected! Published Home Assistant discovery for {synced} camera(s)."}
            ok = mqtt_service.publish_ha_discovery("test_cam", "Test Security Cam", cfg)
            if not ok:
                raise HTTPException(status_code=400, detail="Could not connect to MQTT broker.")
            return {"success": True, "message": "MQTT connected! Home Assistant discovery published."}

        raise HTTPException(status_code=400, detail=f"Unsupported notification service: {service}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/settings/purge-storage")
async def trigger_storage_purge(user: dict = Depends(require_admin)):
    from app.storage import purge_expired_storage
    res = purge_expired_storage()
    return {"status": "ok", "result": res}

# ----------------- SYSTEM LOGS & AUDIT -----------------

@app.get("/api/system/logs")
async def get_logs_endpoint(
    level: str = "ALL",
    component: str = "ALL",
    search: str = "",
    limit: int = 250,
    user: dict = Depends(require_admin)
):
    """Returns system logs with severity and component filtering."""
    logs = get_system_logs(level=level, component=component, search=search, limit=limit)
    return {"count": len(logs), "logs": logs}

@app.post("/api/system/logs/clear")
async def clear_logs_endpoint(user: dict = Depends(require_admin)):
    """Clears system logs from database and memory."""
    clear_system_logs()
    logger.info(f"System logs cleared by user '{user['username']}'", component="system")
    return {"status": "cleared"}

@app.get("/api/security/login-audit")
async def get_login_audit_endpoint(limit: int = 100, user: dict = Depends(require_admin)):
    """Retrieves security audit logs of authentication attempts."""
    logs = get_login_audit_logs(limit=limit)
    now = time.time()
    past_24h = now - 86400
    failed_24h = sum(1 for l in logs if l.get("status") == "FAILED" and l.get("timestamp", 0) >= past_24h)
    success_24h = sum(1 for l in logs if l.get("status") == "SUCCESS" and l.get("timestamp", 0) >= past_24h)
    return {
        "stats": {
            "total_recorded": len(logs),
            "failed_attempts_24h": failed_24h,
            "successful_logins_24h": success_24h
        },
        "audit_logs": logs
    }

@app.post("/api/security/login-audit/clear")
async def clear_login_audit_endpoint(user: dict = Depends(require_admin)):
    """Clears authentication security audit trail."""
    clear_login_audit_logs()
    logger.info(f"Security login audit trail cleared by user '{user['username']}'", component="security")
    return {"status": "cleared"}

# ----------------- BLOCKED IPS DEFENSE -----------------

@app.get("/api/security/blocked-ips")
async def get_blocked_ips_endpoint(user: dict = Depends(require_admin)):
    """Lists all blocked IP addresses with lock reason and timestamp."""
    return {"blocked_ips": get_blocked_ips()}

@app.delete("/api/security/blocked-ips/{ip:path}")
async def unblock_ip_endpoint(ip: str, user: dict = Depends(require_admin)):
    """Unblocks an IP address, clearing failure count and active lock."""
    success = unblock_ip(ip)
    record_login_audit(user["username"], ip, "Control Panel", "UNBLOCKED", f"IP address {ip} unblocked by administrator")
    logger.info(f"IP address '{ip}' unblocked by user '{user['username']}' (success={success})", component="security")
    return {"status": "unblocked", "ip": ip, "success": success}

@app.post("/api/security/blocked-ips")
async def block_ip_endpoint(req: BlockIpRequest, user: dict = Depends(require_admin)):
    """Manually blocks an IP address."""
    manually_block_ip(req.ip, req.reason or "Manual block via Control Panel")
    record_login_audit(user["username"], req.ip, "Control Panel", "BLOCKED", f"Manually blocked: {req.reason}")
    logger.warning(f"IP address '{req.ip}' manually blocked by user '{user['username']}'", component="security")
    return {"status": "blocked", "ip": req.ip}

# ----------------- DAILY AI BRIEFING -----------------

@app.get("/api/briefing/today")
async def get_today_briefing(user: dict = Depends(get_current_user)):
    """Generates or returns 24-hour synthesized AI security intelligence briefing."""
    from app.daily_briefing import generate_daily_briefing
    return generate_daily_briefing(hours=24)

@app.post("/api/briefing/generate")
async def trigger_generate_briefing(user: dict = Depends(require_admin)):
    """Triggers an on-demand refresh of the AI security digest."""
    from app.daily_briefing import generate_daily_briefing
    return generate_daily_briefing(hours=24)

# ----------------- HOME ASSISTANT CCTV COMPATIBILITY -----------------

@app.get("/api/ha/cameras")
async def ha_list_cameras(request: Request, user: dict = Depends(verify_ha_integration_auth)):
    """Lists cameras with Home Assistant-compatible snapshot, MJPEG, and RTSP URLs."""
    base_url = str(request.base_url).rstrip("/")
    token_q = request.query_params.get("token")
    suffix = f"?token={token_q}" if token_q else ""
    result = []
    for cam in camera_manager.get_all():
        worker = camera_manager.get_worker(cam.id)
        telem = worker.get_telemetry() if worker else None
        result.append({
            "id": cam.id,
            "name": cam.name,
            "vendor": cam.vendor,
            "model": cam.model,
            "is_online": cam.is_online,
            "ai_enabled": getattr(cam.settings, "ai_enabled", True),
            "fps": telem.fps if telem else 0.0,
            "resolution": telem.resolution if telem else "Unknown",
            "snapshot_url": f"{base_url}/api/ha/cameras/{cam.id}/snapshot{suffix}",
            "mjpeg_url": f"{base_url}/api/ha/cameras/{cam.id}/stream{suffix}",
            "rtsp_main_url": cam.main_stream_url,
            "rtsp_sub_url": cam.sub_stream_url,
        })
    return {"count": len(result), "cameras": result}


@app.get("/api/ha/cameras/{camera_id}/snapshot")
async def ha_camera_snapshot(camera_id: str, user: dict = Depends(verify_ha_integration_auth)):
    """Returns the latest AI-annotated JPEG snapshot for Home Assistant camera entities."""
    worker = camera_manager.get_worker(camera_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Camera not found")
    jpeg = worker.get_latest_jpeg() or camera_manager.take_snapshot(camera_id)
    if not jpeg:
        raise HTTPException(status_code=503, detail="Camera snapshot not yet available")
    return Response(content=jpeg, media_type="image/jpeg")


@app.get("/api/ha/cameras/{camera_id}/stream")
async def ha_camera_stream(camera_id: str, user: dict = Depends(verify_ha_integration_auth)):
    """Streams AI-annotated MJPEG video for Home Assistant MJPEG/Generic Camera integration."""
    worker = camera_manager.get_worker(camera_id)
    if not worker:
        raise HTTPException(status_code=404, detail="Camera stream inactive")

    async def frame_generator():
        last_frame_ref = None
        while True:
            jpeg = worker.get_latest_jpeg()
            if jpeg is not None and jpeg is not last_frame_ref:
                last_frame_ref = jpeg
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
                )
                await asyncio.sleep(0.015)
            else:
                await asyncio.sleep(0.015)

    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


@app.post("/api/ha/sync")
async def ha_sync_discovery(user: dict = Depends(verify_ha_integration_auth)):
    """Publishes Home Assistant MQTT auto-discovery configs for all cameras."""
    from app.mqtt_client import mqtt_service

    settings = get_system_settings()
    cfg = settings.notifications.mqtt
    if not cfg.enabled:
        raise HTTPException(status_code=400, detail="MQTT integration is disabled in Gawkr settings")
    cams = camera_manager.get_all()
    synced = mqtt_service.sync_all_cameras(cams, cfg)
    return {"status": "synced", "cameras_synced": synced, "total_cameras": len(cams)}


# ----------------- WEBSOCKET ALERTS -----------------

@app.websocket("/api/ws/events")
async def websocket_events_endpoint(websocket: WebSocket):
    # Verify token from query parameter (?token=...) or Authorization header (Bearer ...)
    token = websocket.query_params.get("token")
    if not token:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
    if not token or not decode_access_token(token):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await notification_manager.connect(websocket)
    try:
        while True:
            # Keepalive listener
            data = await websocket.receive_text()
    except WebSocketDisconnect:
        notification_manager.disconnect(websocket)
    except Exception:
        notification_manager.disconnect(websocket)

# ----------------- ANDROID APK DOWNLOAD -----------------

@app.get("/api/download/gawkr.apk")
@app.head("/api/download/gawkr.apk")
@app.get("/gawkr.apk")
@app.head("/gawkr.apk")
async def download_gawkr_apk():
    """Serves the compiled Gawkr Android APK with native background push notifications."""
    for p in [
        Path(__file__).resolve().parent.parent / "downloads" / "gawkr.apk",
        Path("/app/downloads/gawkr.apk"),
        Path("/app/frontend/dist/gawkr.apk"),
        Path(__file__).resolve().parent.parent.parent / "frontend" / "dist" / "gawkr.apk",
        Path(__file__).resolve().parent.parent.parent / "android" / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk",
    ]:
        if p.exists() and p.is_file():
            return FileResponse(
                str(p),
                media_type="application/vnd.android.package-archive",
                filename="gawkr.apk",
                headers={"X-Content-Type-Options": "nosniff"}
            )
    raise HTTPException(status_code=404, detail="Gawkr APK not found. Please build the Android package.")

# ----------------- FRONTEND STATIC SERVING (IF BUILT) -----------------
for candidate in [
    Path(__file__).resolve().parent.parent.parent / "frontend" / "dist",
    Path(__file__).resolve().parent.parent / "frontend" / "dist",
    Path("/app/frontend/dist"),
]:
    if candidate.exists() and (candidate / "index.html").exists():
        app.mount("/", StaticFiles(directory=str(candidate), html=True), name="static")
        print(f"Mounted frontend static files from: {candidate}")
        break

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
