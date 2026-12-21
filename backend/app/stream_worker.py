import os
os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;5000000"

import threading
import time
import uuid
import math
import collections
import subprocess
import shutil
from pathlib import Path
from typing import Optional, List, Dict, Any, Deque
import numpy as np
import cv2
from app.config import RECORDINGS_DIR, SNAPSHOTS_DIR, TIMELAPSES_DIR
from app.models import CameraModel, StreamTelemetry, DetectionEvent, DetectionObject
from app.inference import inference_engine
from app.storage import save_snapshot_image, save_event_to_db, update_event_video_clip
from app.hardware import detect_hardware_capabilities, get_ffmpeg_encode_args
from app.logger import logger

def _mask_rtsp_url(url: str) -> str:
    """Masks credentials in RTSP URL for secure logging."""
    if not url:
        return ""
    import re
    return re.sub(r'://([^:]+):([^@]+)@', r'://\1:****@', url)

class CameraStreamWorker:
    def __init__(self, camera: CameraModel, notification_callback=None):
        self.camera = camera
        self.notification_callback = notification_callback
        self.is_running = False
        self.thread: Optional[threading.Thread] = None
        
        self.latest_frame: Optional[np.ndarray] = None
        self.latest_jpeg: Optional[bytes] = None
        self.latest_detections = []
        self.frame_lock = threading.Lock()

        # Decoupled high-speed raw RTSP capture buffer
        self.raw_frame: Optional[np.ndarray] = None
        self.raw_frame_lock = threading.Lock()
        self.raw_frame_time = 0.0
        self.capture_thread: Optional[threading.Thread] = None
        self.ai_thread: Optional[threading.Thread] = None
        
        # Pre-roll ring buffer (stores recent frames in memory)
        # Up to 6 seconds of pre-roll at 25 FPS = 150 frames
        self.pre_roll_buffer: Deque[np.ndarray] = collections.deque(maxlen=150)
        self.last_preroll_time = 0.0
        self.active_recordings: List[Dict[str, Any]] = []
        self.recording_lock = threading.Lock()
        self.is_recording_clip: bool = False
        self.recording_event_id: Optional[str] = None
        self.last_active_detection_time: float = 0.0
        
        # False-alert prevention: multi-frame persistence filter
        self.consecutive_detection_count = 0
        self.last_alert_time = 0.0
        
        # Stationary Vehicle & Motion Tracking
        self.tracked_vehicles: List[Dict[str, Any]] = []
        self.last_ai_description: Optional[str] = None
        self.worker_start_time: float = time.time()

        # Time-Lapse Session State
        self.timelapse_lock = threading.Lock()
        self.timelapse_active: bool = False
        self.timelapse_session_id: Optional[str] = None
        self.timelapse_title: Optional[str] = None
        self.timelapse_interval: float = 10.0
        self.timelapse_output_fps: int = 30
        self.timelapse_duration_minutes: int = 0
        self.timelapse_start_time: float = 0.0
        self.timelapse_last_capture: float = 0.0
        self.timelapse_frame_count: int = 0
        self.timelapse_dir: Optional[Path] = None
        
        # Telemetry
        self.fps = 0.0
        self.bitrate_kbps = 0
        self.ai_latency_ms = 0.0
        self.dropped_frames = 0
        self.resolution = "1280x720"
        
        self.frame_counter = 0
        self.byte_counter = 0
        self.last_stat_time = time.time()

    def start(self):
        if not self.is_running:
            self.is_running = True
            self.worker_start_time = time.time()
            if not self.camera.is_simulation:
                self.capture_thread = threading.Thread(target=self._capture_loop, daemon=True)
                self.capture_thread.start()
                if getattr(self.camera.settings, 'ai_enabled', True):
                    self.ai_thread = threading.Thread(target=self._ai_loop, daemon=True)
                    self.ai_thread.start()
            self.thread = threading.Thread(target=self._run_loop, daemon=True)
            self.thread.start()

    def stop(self):
        if self.timelapse_active:
            try:
                self.stop_timelapse(compile_video=True)
            except Exception as e:
                print(f"Error compiling timelapse on stop: {e}")
        self.is_running = False
        if self.capture_thread and self.capture_thread.is_alive():
            self.capture_thread.join(timeout=1.0)
        if self.ai_thread and self.ai_thread.is_alive():
            self.ai_thread.join(timeout=1.0)
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.0)

    def _generate_synthetic_frame(self, t: float) -> np.ndarray:
        """Generates a realistic surveillance camera simulation with moving objects and timecode."""
        w, h = 1280, 720
        frame = np.zeros((h, w, 3), dtype=np.uint8)
        
        # Driveway / building gradient background
        for y in range(h):
            r = int(16 + (y / h) * 18)
            g = int(22 + (y / h) * 20)
            b = int(30 + (y / h) * 22)
            frame[y, :] = [b, g, r]

        # Draw driveway floor & wall perspective
        cv2.line(frame, (0, 480), (w, 480), (45, 55, 65), 2)
        cv2.line(frame, (200, 480), (50, 720), (40, 50, 60), 2)
        cv2.line(frame, (w - 200, 480), (w - 50, 720), (40, 50, 60), 2)
        
        # Simulated person movement on a 30s cycle (visible 4s-16s)
        cycle = (t * 0.15) % 30.0
        if 4.0 <= cycle <= 16.0:
            progress = (cycle - 4.0) / 12.0
            px = int((0.15 + progress * 0.65) * w)
            py = int((0.45 + 0.03 * math.sin(cycle * 3.0)) * h)
            pw = int(0.10 * w)
            ph = int(0.32 * h)
            
            # Head
            cv2.circle(frame, (px + pw // 2, py + ph // 6), ph // 8, (190, 210, 230), -1)
            # Torso
            cv2.rectangle(frame, (px + pw // 4, py + ph // 3), (px + 3 * pw // 4, py + 2 * ph // 3), (80, 110, 160), -1)
            # Legs
            cv2.line(frame, (px + pw // 3, py + 2 * ph // 3), (px + pw // 4, py + ph), (50, 60, 80), 6)
            cv2.line(frame, (px + 2 * pw // 3, py + 2 * ph // 3), (px + 3 * pw // 4, py + ph), (50, 60, 80), 6)

        # Draw HUD overlay
        timestamp_str = time.strftime("%Y-%m-%d %H:%M:%S")
        cv2.putText(frame, f"CAM: {self.camera.name.upper()}", (30, 45), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
        cv2.putText(frame, timestamp_str, (30, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 230, 160), 1)
        cv2.putText(frame, "LIVE - NVDEC HW DECODE", (w - 320, 45), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 210, 255), 1)
        
        # Scanline effect
        frame[::4, :, :] = (frame[::4, :, :] * 0.94).astype(np.uint8)
        return frame

    @staticmethod
    def _box_iou(box_a: List[float], box_b: List[float]) -> float:
        """Computes Intersection over Union (IoU) between two [ymin, xmin, ymax, xmax] boxes."""
        ay1, ax1, ay2, ax2 = box_a
        by1, bx1, by2, bx2 = box_b
        iy1, ix1 = max(ay1, by1), max(ax1, bx1)
        iy2, ix2 = min(ay2, by2), min(ax2, bx2)
        inter_h = max(0.0, iy2 - iy1)
        inter_w = max(0.0, ix2 - ix1)
        inter = inter_h * inter_w
        if inter <= 0.0:
            return 0.0
        area_a = max(0.0, ay2 - ay1) * max(0.0, ax2 - ax1)
        area_b = max(0.0, by2 - by1) * max(0.0, bx2 - bx1)
        union = area_a + area_b - inter
        return inter / union if union > 0.0 else 0.0

    def _evaluate_vehicle_motion(self, detections: List[Any], current_time: float) -> List[Any]:
        """
        Tracks vehicle and stationary object spatial positions over time using both IoU overlap and centroid distance
        to prevent repetitive false alerts from parked vehicles under IR glare or passing-shadow box jitter.
        """
        TRACKED_STATIC_LABELS = {"car", "truck", "motorcycle", "bus", "bicycle"}
        in_startup_warmup = (current_time - getattr(self, "worker_start_time", current_time)) < 8.0
        processed = []
        
        for det in detections:
            ymin, xmin, ymax, xmax = det.box
            cx = (xmin + xmax) / 2.0
            cy = (ymin + ymax) / 2.0
            is_vehicle_label = det.label in TRACKED_STATIC_LABELS
            
            # Allow tracking for vehicles, bicycles, and static candidate detections (e.g. low-confidence person)
            should_track = is_vehicle_label or (det.label == "person" and det.confidence < 0.65)
            if not should_track:
                # Dynamic non-vehicle subjects with strong confidence are active
                det.is_stationary = False
                det.has_moved = True
                processed.append(det)
                continue
                
            # Match against tracked objects using IoU overlap first, then centroid proximity
            best_match = None
            best_score = -1.0
            
            for tracked in self.tracked_vehicles:
                t_is_vehicle = tracked.get("label") in TRACKED_STATIC_LABELS
                if t_is_vehicle != is_vehicle_label:
                    continue
                t_anchor = tracked.get("anchor_box") or tracked.get("box")
                iou = self._box_iou(det.box, t_anchor) if t_anchor else 0.0
                tcx, tcy = tracked["centroid"]
                dist = math.hypot(cx - tcx, cy - tcy)
                if iou >= 0.40 or dist < 0.09:
                    score = iou + max(0.0, 0.25 - dist)
                    if score > best_score:
                        best_score = score
                        best_match = tracked
                    
            if best_match is not None:
                # Same object matched to existing tracked vehicle/static target
                best_match["last_seen"] = current_time
                best_match["centroid"] = (cx, cy)
                best_match["box"] = list(det.box)
                best_match["still_frames"] = best_match.get("still_frames", 0) + 1
                
                # Compare against anchored parked position so IR/shadow edge jitter doesn't cause drift
                anchor_box = best_match.get("anchor_box") or best_match.get("box")
                iou_anchor = self._box_iou(det.box, anchor_box) if anchor_box else 0.0
                last_alert_cx, last_alert_cy = best_match.get("last_alert_pos", (cx, cy))
                alert_displacement = math.hypot(cx - last_alert_cx, cy - last_alert_cy)
                
                # Require BOTH low overlap with parked anchor AND real spatial displacement to declare motion
                if iou_anchor < 0.50 and alert_displacement >= 0.12:
                    det.is_stationary = False
                    det.has_moved = True
                else:
                    det.is_stationary = True
                    det.has_moved = False
            else:
                # Newly detected object: silently baseline already-parked vehicles during startup warmup
                if is_vehicle_label and in_startup_warmup:
                    det.is_stationary = True
                    det.has_moved = False
                else:
                    det.is_stationary = False
                    det.has_moved = True
                self.tracked_vehicles.append({
                    "centroid": (cx, cy),
                    "box": list(det.box),
                    "anchor_box": list(det.box),
                    "label": det.label,
                    "first_seen": current_time,
                    "last_seen": current_time,
                    "last_alert_pos": (cx, cy),
                    "still_frames": 1
                })
                
            processed.append(det)
            
        # Keep parked vehicles remembered for 4 hours (survives night IR flicker/confidence dips);
        # prune non-vehicle static candidates after 10 minutes.
        self.tracked_vehicles = [
            v for v in self.tracked_vehicles 
            if (current_time - v.get("last_seen", current_time)) < (14400.0 if v.get("label") in TRACKED_STATIC_LABELS else 600.0)
        ]
        
        return processed

    def _process_ai_vision_and_dispatch(self, evt: DetectionEvent, snap_frame: np.ndarray, snap_path: Path, stationary_note: Optional[str] = None):
        """Asynchronously calls AI Vision Enhancement API and dispatches outbound notifications concurrently."""
        try:
            from app.ai_vision import analyze_snapshot_with_ai
            from app.notification_dispatchers import dispatch_event_notifications
            from app.storage import get_system_settings, update_event_ai_description

            sys_settings = get_system_settings()

            def _run_ai_vision():
                if sys_settings.ai_vision.enabled:
                    try:
                        detected_labels = [getattr(o, 'label', str(o)) for o in (evt.objects or [])]
                        ai_res = analyze_snapshot_with_ai(
                            snap_frame,
                            sys_settings.ai_vision,
                            last_description=self.last_ai_description,
                            stationary_objects_note=stationary_note,
                            memory_config=sys_settings.ai_memory,
                            detected_objects=detected_labels,
                            camera_name=self.camera.name,
                            scene_brief=getattr(self.camera.settings, "scene_brief", "")
                        )
                        evt.ai_description = ai_res.get("description")
                        evt.threat_level = ai_res.get("threat_level", "Safe")
                        if evt.ai_description:
                            self.last_ai_description = evt.ai_description
                        update_event_ai_description(evt.id, evt.ai_description, evt.threat_level)
                        
                        # Broadcast updated event with AI description to Web App
                        if self.notification_callback:
                            self.notification_callback(evt)
                    except Exception as err:
                        print(f"AI Vision background error: {err}")

            vision_thread = None
            if sys_settings.ai_vision.enabled:
                vision_thread = threading.Thread(target=_run_ai_vision, daemon=True)
                vision_thread.start()
                # Wait up to 15 seconds so local Ollama (including cold VRAM load ~4.7s) completes
                # before false-alarm suppression and MQTT/notification dispatch
                vision_thread.join(timeout=15.0)

            # False Alarm Suppression:
            # 1. Explicit zero-activity / empty-scene confirmations from AI Vision
            # 2. Parked-car-only descriptions with no people, animals, or motion
            desc_lower = (evt.ai_description or "").lower()
            false_alarm_keywords = [
                "no people are visible", "no people or dynamic activity",
                "no people or vehicles in motion", "no activity or movement",
                "no movement visible", "no activity visible", "appears to be undisturbed",
                "remains empty", "garden is empty", "empty garden",
                "empty with no people", "no dynamic activity", "no activity present",
                "vacant", "blissfully vacant", "delightfully empty", "completely empty",
                "abandoned by humanity", "deserted", "unoccupied", "no persons",
                "no human", "no pedestrians", "no one is visible", "no visible person",
                "scene is empty", "driveway is empty", "area is empty", "quiet with no activity",
                "no visible activity", "no visible movement", "no signs of activity", "no movement in the scene"
            ]
            dynamic_subject_keywords = [
                "person", "people", "man", "woman", "child", "courier", "driver", "pedestrian",
                "walking", "running", "standing", "approaching", "leaving", "carrying", "opening",
                "dog", "cat", "animal", "pet", "fox", "bird",
                "in motion", "moving", "driving", "arriving", "departing", "pulling in", "backing out", "reversing"
            ]
            is_parked_car_only = (
                (evt.threat_level == "Safe")
                and ("parked" in desc_lower)
                and any(v in desc_lower for v in ("car", "suv", "van", "vehicle", "truck"))
                and not any(d in desc_lower for d in dynamic_subject_keywords)
            )
            is_confirmed_false_alarm = (
                (evt.threat_level == "Safe") and any(k in desc_lower for k in false_alarm_keywords)
            ) or is_parked_car_only
            if is_confirmed_false_alarm:
                reason_tag = "parked-car-only" if is_parked_car_only else "no dynamic activity"
                print(f"False alert suppressed for {evt.camera_name}: AI Vision confirmed {reason_tag}.")
                try:
                    from app.storage import delete_event_from_db
                    delete_event_from_db(evt.id)
                except Exception as del_err:
                    print(f"Error pruning false alarm event from DB: {del_err}")
                return

            # Outbound notifications (Telegram, Discord, Slack, Pushover)
            dispatch_event_notifications(evt, sys_settings.notifications, snapshot_path=str(snap_path))
        except Exception as e:
            print(f"Vision enhancement / notification dispatch error: {e}")

    def _record_event_clip_async(self, event_id: str, pre_roll_frames: List[np.ndarray], post_roll_seconds: int = 10):
        """Asynchronously records pre-roll and real-time frames into an H.264 MP4 with dynamic activity continuation."""
        def _recorder():
            self.is_recording_clip = True
            self.recording_event_id = event_id
            try:
                # Synchronize recording frame rate to stream FPS
                clip_fps = max(10, min(30, int(round(self.fps)))) if self.fps > 5 else 20
                frame_interval = 1.0 / clip_fps

                cam_settings = getattr(self.camera, 'settings', None)
                min_rec = getattr(cam_settings, 'min_recording_seconds', 15) if cam_settings else 15
                max_rec = getattr(cam_settings, 'max_recording_seconds', 300) if cam_settings else 300
                post_roll = getattr(cam_settings, 'post_roll_seconds', post_roll_seconds) if cam_settings else post_roll_seconds
                extend_active = getattr(cam_settings, 'extend_while_active', True) if cam_settings else True

                # Determine recording resolution from pre-roll frames or current frame
                if pre_roll_frames:
                    h, w = pre_roll_frames[0].shape[:2]
                elif self.latest_frame is not None:
                    h, w = self.latest_frame.shape[:2]
                else:
                    w, h = 640, 360
                w = (w // 2) * 2
                h = (h // 2) * 2

                out_filename = f"{self.camera.id}_{event_id}.mp4"
                from app.storage import resolve_storage_dir, get_system_settings
                rec_dir = resolve_storage_dir(get_system_settings().storage.recordings_dir, RECORDINGS_DIR)
                out_path = rec_dir / out_filename
                temp_out_path = rec_dir / f"tmp_{out_filename}"

                # Retrieve configured hardware backend and encoding parameters
                hw_backend = getattr(cam_settings, 'hw_accel_backend', 'auto') if cam_settings else 'auto'
                preset = getattr(cam_settings, 'encoding_preset', 'ultrafast') if cam_settings else 'ultrafast'
                crf = getattr(cam_settings, 'encoding_crf', 26) if cam_settings else 26

                encode_args = get_ffmpeg_encode_args(backend=hw_backend, preset=preset, crf=crf)

                # Launch FFmpeg pipe process
                cmd = [
                    'ffmpeg', '-y',
                    '-f', 'rawvideo',
                    '-vcodec', 'rawvideo',
                    '-s', f'{w}x{h}',
                    '-pix_fmt', 'bgr24',
                    '-r', str(clip_fps),
                    '-i', '-',
                    *encode_args,
                    str(temp_out_path)
                ]

                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE
                )

                # 1. Feed pre-roll buffer frames immediately into encoder
                total_written = 0
                for f in pre_roll_frames:
                    if f.shape[:2] != (h, w):
                        f = cv2.resize(f, (w, h))
                    try:
                        proc.stdin.write(f.tobytes())
                        total_written += 1
                    except (BrokenPipeError, IOError):
                        break

                # 2. Dynamic recording loop: keep recording while people/active motion persist
                record_start = time.time()
                last_active_time = record_start

                while self.is_running:
                    time.sleep(frame_interval)
                    now = time.time()
                    elapsed = now - record_start

                    # Grab latest live camera frame
                    frame_to_write = None
                    with self.frame_lock:
                        if self.latest_frame is not None:
                            frame_to_write = self.latest_frame if self.latest_frame.shape[:2] == (h, w) else cv2.resize(self.latest_frame, (w, h))

                    if frame_to_write is not None:
                        try:
                            proc.stdin.write(frame_to_write.tobytes())
                            total_written += 1
                        except (BrokenPipeError, IOError):
                            logger.warning(f"FFmpeg stdin broken during event recording for {self.camera.name}", component="recording")
                            break

                    # Check for active detections (persons or moving triggers)
                    is_active = False
                    if self.last_active_detection_time > 0 and (now - self.last_active_detection_time) < 2.5:
                        is_active = True
                    elif any(d.label == "person" for d in getattr(self, 'latest_detections', [])):
                        is_active = True

                    if is_active:
                        last_active_time = now

                    # Hard maximum recording limit reached (e.g. 5 minutes)
                    if elapsed >= max_rec:
                        logger.info(f"Event clip for {self.camera.name} reached max duration ({max_rec}s, {total_written} frames)", component="recording")
                        break

                    # Minimum clip length guarantee
                    if elapsed < min_rec:
                        continue

                    # If dynamic extension disabled, stop after fixed post_roll
                    if not extend_active:
                        if elapsed >= (min_rec + post_roll):
                            break
                        continue

                    # Scene clear check: stop once no people or motion for post_roll seconds
                    if (now - last_active_time) >= post_roll:
                        logger.info(f"Scene clear for {post_roll}s on {self.camera.name}. Concluding event recording ({elapsed:.1f}s, {total_written} frames)", component="recording")
                        break

                # Finish encoding
                stderr_text = ""
                try:
                    if proc.stdin and not proc.stdin.closed:
                        proc.stdin.close()
                    proc.wait(timeout=15)
                    if proc.stderr:
                        err_bytes = proc.stderr.read()
                        if err_bytes:
                            stderr_text = err_bytes.decode('utf-8', errors='ignore')
                except subprocess.TimeoutExpired:
                    proc.kill()
                    stderr_text = "FFmpeg encoding timed out after 15s"
                except Exception as e:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    stderr_text = f"FFmpeg wait error: {e}"
                finally:
                    if proc.stderr:
                        try:
                            proc.stderr.close()
                        except Exception:
                            pass

                video_url = None
                # Atomically promote temporary file to final output path
                if proc.returncode == 0 and temp_out_path.exists() and temp_out_path.stat().st_size > 1024:
                    try:
                        if out_path.exists():
                            out_path.unlink()
                        temp_out_path.replace(out_path)
                        video_url = f"/api/recordings/{out_filename}"
                        logger.info(f"Recorded event clip successfully: {out_filename} ({total_written} frames @ {clip_fps} FPS)", component="recording")
                    except Exception as promote_err:
                        logger.error(f"Failed to promote clip {out_filename}: {promote_err}", component="recording")
                else:
                    logger.error(
                        f"Failed to produce valid recording clip {out_filename} (exit code: {proc.returncode})",
                        component="recording",
                        details=stderr_text[:400] if stderr_text else "Output clip missing or under 1KB"
                    )
                    if temp_out_path.exists():
                        try: temp_out_path.unlink()
                        except Exception: pass

                # Update DB and notify if valid clip was created (clear if failed)
                if video_url:
                    update_event_video_clip(event_id, video_url)
                else:
                    update_event_video_clip(event_id, None)

                if self.notification_callback:
                    # Send updated event notification
                    updated_evt = DetectionEvent(
                        id=event_id,
                        camera_id=self.camera.id,
                        camera_name=self.camera.name,
                        timestamp=time.time(),
                        objects=self.latest_detections,
                        snapshot_url=f"/api/snapshots/{self.camera.id}_{event_id}.jpg",
                        video_clip_url=video_url
                    )
                    self.notification_callback(updated_evt)
            except Exception as e:
                print(f"Clip recording error: {e}")
            finally:
                self.is_recording_clip = False
                self.recording_event_id = None

        t = threading.Thread(target=_recorder, daemon=True)
        t.start()

    def trigger_manual_alert(self):
        """Forces an instant AI alert and video clip for testing on-demand."""
        with self.frame_lock:
            frame = self.latest_frame.copy() if self.latest_frame is not None else None
            pre_roll = list(self.pre_roll_buffer)
            
        if frame is None:
            return None
            
        event_id = str(uuid.uuid4())[:8]
        snap_url = save_snapshot_image(self.camera.id, frame, event_id)
        
        rec_mode = getattr(self.camera.settings, 'recording_mode', 'ai_event')
        is_rec_enabled = rec_mode in ['ai_event', 'continuous']
        clip_url = f"/api/recordings/{self.camera.id}_{event_id}.mp4" if is_rec_enabled else None
        
        event = DetectionEvent(
            id=event_id,
            camera_id=self.camera.id,
            camera_name=self.camera.name,
            timestamp=time.time(),
            objects=self.latest_detections or [],
            snapshot_url=snap_url,
            video_clip_url=clip_url
        )
        save_event_to_db(event)
        
        try:
            from app.incident_correlator import ingest_event_into_incidents
            ingest_event_into_incidents(event)
        except Exception:
            pass

        if self.notification_callback:
            self.notification_callback(event)
            
        # Spawn AI Vision enhancement & notifications
        snap_path = SNAPSHOTS_DIR / f"{self.camera.id}_{event_id}.jpg"
        threading.Thread(
            target=self._process_ai_vision_and_dispatch,
            args=(event, frame.copy(), snap_path),
            daemon=True
        ).start()
            
        # Spawn clip recording
        post_roll = getattr(self.camera.settings, 'post_roll_seconds', 10)
        self._record_event_clip_async(event_id, pre_roll, post_roll_seconds=post_roll)
        return event

    def _capture_loop(self):
        """Dedicated high-speed thread that drains the RTSP buffer in real-time over TCP."""
        stream_url = self.camera.sub_stream_url or self.camera.main_stream_url
        cap = None
        consecutive_errors = 0
        last_success_time = time.time()
        last_error_log_time = 0.0
        was_online: Optional[bool] = None
        
        while self.is_running:
            if cap is None or not cap.isOpened():
                now = time.time()
                self.camera.is_online = False
                self.camera.error = "Connection failed: unable to open RTSP stream"
                if was_online is not False or (now - last_error_log_time >= 30.0):
                    last_error_log_time = now
                    details = f"RTSP URL: {_mask_rtsp_url(stream_url)}"
                    if was_online is False and (now - last_success_time > 30.0):
                        logger.critical(
                            f"Camera '{self.camera.name}' ({self.camera.ip}) feed OFFLINE: stream connection unreachable",
                            component="stream",
                            details=details
                        )
                    else:
                        logger.error(
                            f"Camera '{self.camera.name}' ({self.camera.ip}) feed connection failed: unable to open stream",
                            component="stream",
                            details=details
                        )
                    was_online = False

                try:
                    if cap:
                        cap.release()
                except Exception:
                    pass
                cap = cv2.VideoCapture(stream_url, cv2.CAP_FFMPEG)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                time.sleep(1.0)
                consecutive_errors = 0
                continue
                
            ret, frame = cap.read()
            now = time.time()
            if not ret or frame is None:
                consecutive_errors += 1
                self.dropped_frames += 1
                # If reading fails continuously for > 2 seconds or 20 frames, force a clean socket reconnect
                if consecutive_errors > 20 or (now - last_success_time > 2.5):
                    self.camera.is_online = False
                    self.camera.error = "Stream read timeout: no video frames received"
                    if now - last_error_log_time >= 30.0:
                        last_error_log_time = now
                        if consecutive_errors > 60 or (now - last_success_time > 30.0):
                            logger.critical(
                                f"Camera '{self.camera.name}' ({self.camera.ip}) feed OFFLINE: stream disconnected for over 30s",
                                component="stream",
                                details=f"Dropped frames: {self.dropped_frames}"
                            )
                        else:
                            logger.error(
                                f"Camera '{self.camera.name}' ({self.camera.ip}) feed frame loss: packet timeout",
                                component="stream",
                                details=f"Consecutive errors: {consecutive_errors}"
                            )
                    try:
                        cap.release()
                    except Exception:
                        pass
                    cap = None
                    consecutive_errors = 0
                    was_online = False
                    time.sleep(0.5)
                else:
                    time.sleep(0.02)
                continue
                
            consecutive_errors = 0
            last_success_time = now
            self.camera.is_online = True
            self.camera.error = None
            if was_online is False or was_online is None:
                logger.info(
                    f"Camera '{self.camera.name}' feed restored and online ({frame.shape[1]}x{frame.shape[0]})",
                    component="stream",
                    details=f"Camera ID: {self.camera.id}"
                )
                was_online = True
            self.camera.is_online = True
            self.camera.error = None
            
            with self.raw_frame_lock:
                self.raw_frame = frame
                self.raw_frame_time = now
                self.resolution = f"{frame.shape[1]}x{frame.shape[0]}"

        if cap:
            try:
                cap.release()
            except Exception:
                pass

    def _run_loop(self):
        """Dedicated high-speed live rendering pipeline running at full camera FPS (15-30 FPS)."""
        self.camera.is_online = True
        last_processed_time = 0.0
        
        while self.is_running:
            loop_start = time.time()
            
            if self.camera.is_simulation:
                frame = self._generate_synthetic_frame(loop_start)
                self.resolution = f"{frame.shape[1]}x{frame.shape[0]}"
                time.sleep(0.04) # ~25 FPS
            else:
                with self.raw_frame_lock:
                    if self.raw_frame is None or self.raw_frame_time == last_processed_time:
                        frame = None
                    else:
                        frame = self.raw_frame
                        last_processed_time = self.raw_frame_time

                if frame is None:
                    time.sleep(0.005)
                    continue

            fh, fw = frame.shape[:2]

            # Fast preview frame (downscaled if >960w to conserve bandwidth and avoid heavy copies)
            if fw > 960:
                preview_frame = cv2.resize(frame, (960, int(fh * 960 / fw)))
            else:
                preview_frame = frame.copy()

            h, w = preview_frame.shape[:2]

            # Apply privacy masks directly to preview frame
            if hasattr(self.camera, 'settings') and self.camera.settings.zones:
                for z in self.camera.settings.zones:
                    if getattr(z, 'enabled', True) and getattr(z, 'zone_type', 'include') == 'privacy_mask' and len(z.points) >= 3:
                        mask_pts = np.array([[int(p[0] * w), int(p[1] * h)] for p in z.points], np.int32)
                        cv2.fillPoly(preview_frame, [mask_pts], (16, 16, 18))
                        cv2.putText(preview_frame, "PRIVACY MASK", (mask_pts[0][0] + 6, max(20, mask_pts[0][1] + 18)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.42, (110, 110, 120), 1)

            # Draw zones
            if hasattr(self.camera, 'settings') and self.camera.settings.zones:
                for zone in self.camera.settings.zones:
                    if getattr(zone, 'enabled', True) and len(zone.points) >= 3:
                        ztype = getattr(zone, 'zone_type', 'include')
                        if ztype == 'privacy_mask':
                            continue
                        pts = np.array([[int(p[0] * w), int(p[1] * h)] for p in zone.points], np.int32)
                        if ztype == 'exclude':
                            cv2.polylines(preview_frame, [pts], True, (40, 70, 245), 2)
                            cv2.putText(preview_frame, f"EXCLUDE: {zone.name.upper()}", (pts[0][0], max(16, pts[0][1] - 8)),
                                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, (40, 70, 245), 1)
                        else:
                            cv2.polylines(preview_frame, [pts], True, (0, 220, 140), 2)
                            cv2.putText(preview_frame, f"ZONE: {zone.name.upper()}", (pts[0][0], max(16, pts[0][1] - 8)),
                                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 220, 140), 1)

            # Draw AI Detections (asynchronously computed from background AI worker)
            for det in list(self.latest_detections):
                ymin, xmin, ymax, xmax = det.box
                bx1, by1 = int(xmin * w), int(ymin * h)
                bx2, by2 = int(xmax * w), int(ymax * h)
                
                is_stat = getattr(det, 'is_stationary', False)
                if is_stat:
                    color = (130, 130, 140)
                    badge_text = f"{det.label.upper()} [PARKED]"
                else:
                    color = (0, 230, 255) if det.label == "person" else (255, 160, 50)
                    badge_text = f"{det.label.upper()} {int(det.confidence * 100)}%"
                    if det.label in {"car", "truck", "motorcycle", "bus"} and getattr(det, 'has_moved', False):
                        badge_text += " [MOVING]"

                cv2.rectangle(preview_frame, (bx1, by1), (bx2, by2), color, 2)
                (tw, th), _ = cv2.getTextSize(badge_text, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
                cv2.rectangle(preview_frame, (bx1, by1 - th - 10), (bx1 + tw + 10, by1), color, -1)
                cv2.putText(preview_frame, badge_text, (bx1 + 5, by1 - 5),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (10, 15, 25), 1)

            # Create lightweight web-preview JPEG (max 960w, saves ~85% bandwidth & browser rendering CPU)
            ret, jpeg = cv2.imencode('.jpg', preview_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 74])
            if ret:
                jpeg_bytes = jpeg.tobytes()
                with self.frame_lock:
                    self.latest_frame = frame
                    self.latest_jpeg = jpeg_bytes

                self.frame_counter += 1
                self.byte_counter += len(jpeg_bytes)

            # Add frame to rolling pre-roll buffer synchronized to stream clip FPS
            clip_fps = max(10, min(30, int(round(self.fps)))) if self.fps > 5 else 20
            preroll_interval = 1.0 / clip_fps
            now = time.time()
            if now - self.last_preroll_time >= (preroll_interval * 0.90):
                self.last_preroll_time = now
                target_w = 640
                target_h = int(fh * target_w / fw)
                target_w = (target_w // 2) * 2
                target_h = (target_h // 2) * 2
                with self.frame_lock:
                    self.pre_roll_buffer.append(cv2.resize(frame, (target_w, target_h)))

            now = time.time()
            if self.timelapse_active:
                self._check_timelapse_tick(frame, now)

            if now - self.last_stat_time >= 1.0:
                elapsed = now - self.last_stat_time
                self.fps = round(self.frame_counter / elapsed, 1)
                self.bitrate_kbps = int((self.byte_counter * 8) / (elapsed * 1000))
                self.frame_counter = 0
                self.byte_counter = 0
                self.last_stat_time = now

    def _ai_loop(self):
        """Dedicated background thread for YOLOv8 neural detection & event management."""
        infer_interval = 1.0 / max(1, getattr(self.camera.settings, 'sub_fps', 8))
        last_processed_time = 0.0
        
        while self.is_running:
            loop_start = time.time()
            if not getattr(self.camera.settings, 'ai_enabled', True):
                time.sleep(0.5)
                continue
                
            frame = None
            with self.raw_frame_lock:
                if self.raw_frame is not None and self.raw_frame_time != last_processed_time:
                    frame = self.raw_frame
                    last_processed_time = self.raw_frame_time
                    
            if frame is None:
                time.sleep(0.02)
                continue
                
            effective_threshold = getattr(self.camera.settings, 'confidence_threshold', 0.50)
            class_thresholds = {}
            if getattr(self.camera.settings, 'use_global_threshold', True):
                try:
                    from app.storage import get_system_settings
                    sys_settings = get_system_settings()
                    det_cfg = getattr(sys_settings, 'detection', None)
                    if det_cfg:
                        if hasattr(det_cfg, 'global_confidence_threshold'):
                            effective_threshold = det_cfg.global_confidence_threshold
                        if hasattr(det_cfg, 'person_min_confidence'):
                            class_thresholds['person'] = det_cfg.person_min_confidence
                        if hasattr(det_cfg, 'vehicle_min_confidence'):
                            for vc in ('car', 'truck', 'bus', 'motorcycle'):
                                class_thresholds[vc] = det_cfg.vehicle_min_confidence
                        if hasattr(det_cfg, 'animal_min_confidence'):
                            for ac in ('dog', 'cat'):
                                class_thresholds[ac] = det_cfg.animal_min_confidence
                except Exception:
                    pass

            # Fast downscale for neural network if frame width > 640
            fh, fw = frame.shape[:2]
            if fw > 640:
                ai_input = cv2.resize(frame, (640, int(fh * 640 / fw)))
            else:
                ai_input = frame

            detections, lat_ms = inference_engine.detect(
                ai_input,
                self.camera.settings,
                is_simulation=self.camera.is_simulation,
                effective_threshold=effective_threshold,
                class_thresholds=class_thresholds
            )
            self.ai_latency_ms = lat_ms
            
            alert_detections = [
                d for d in detections
                if d.confidence >= class_thresholds.get(d.label, effective_threshold)
            ]

            evaluated_detections = self._evaluate_vehicle_motion(alert_detections, loop_start)
            self.latest_detections = evaluated_detections

            # Active Deterrence loiter & perimeter dwell evaluation
            try:
                from app.deterrence import active_deterrence_manager
                active_deterrence_manager.evaluate_dwell(
                    self.camera.id,
                    self.camera.name,
                    [d.label for d in evaluated_detections],
                    loop_start
                )
            except Exception:
                pass

            active_trigger_detections = [
                d for d in evaluated_detections
                if not (getattr(d, 'is_stationary', False) and not getattr(d, 'has_moved', True))
            ]

            has_active_people_or_motion = any(
                d.label == "person" or not (getattr(d, 'is_stationary', False) and not getattr(d, 'has_moved', True))
                for d in evaluated_detections
            )
            if has_active_people_or_motion:
                self.last_active_detection_time = loop_start
            
            min_frames = max(1, getattr(self.camera.settings, 'min_confirmation_frames', 2))
            cooldown = getattr(self.camera.settings, 'alert_cooldown_seconds', 45)
            
            if active_trigger_detections:
                self.consecutive_detection_count += 1
            else:
                self.consecutive_detection_count = max(0, self.consecutive_detection_count - 1)
            
            if (self.consecutive_detection_count >= min_frames) and (loop_start - self.last_alert_time >= cooldown):
                self.last_alert_time = loop_start
                self.consecutive_detection_count = 0
                
                for d in evaluated_detections:
                    dcx = (d.box[1] + d.box[3]) / 2.0
                    dcy = (d.box[0] + d.box[2]) / 2.0
                    for tracked in self.tracked_vehicles:
                        tcx, tcy = tracked["centroid"]
                        t_box = tracked.get("anchor_box") or tracked.get("box")
                        iou = self._box_iou(d.box, t_box) if t_box else 0.0
                        if iou >= 0.40 or math.hypot(dcx - tcx, dcy - tcy) < 0.12:
                            tracked["last_alert_pos"] = (dcx, dcy)
                            tracked["anchor_box"] = list(d.box)
                
                event_id = str(uuid.uuid4())[:8]
                snap_url = save_snapshot_image(self.camera.id, frame, event_id)
                
                rec_mode = getattr(self.camera.settings, 'recording_mode', 'ai_event')
                is_rec_enabled = rec_mode in ['ai_event', 'continuous']
                clip_url = f"/api/recordings/{self.camera.id}_{event_id}.mp4" if is_rec_enabled else None

                event_objects = active_trigger_detections if active_trigger_detections else evaluated_detections

                event = DetectionEvent(
                    id=event_id,
                    camera_id=self.camera.id,
                    camera_name=self.camera.name,
                    timestamp=loop_start,
                    objects=event_objects,
                    snapshot_url=snap_url,
                    video_clip_url=clip_url
                )
                save_event_to_db(event)
                
                try:
                    from app.incident_correlator import ingest_event_into_incidents
                    ingest_event_into_incidents(event)
                except Exception:
                    pass

                if self.notification_callback:
                    self.notification_callback(event)
                    
                snap_path = SNAPSHOTS_DIR / f"{self.camera.id}_{event_id}.jpg"
                has_stationary_cars = any(d.label in {"car", "truck", "motorcycle", "bus"} and getattr(d, 'is_stationary', False) for d in evaluated_detections)
                stat_note = "A project or resident vehicle is parked stationary in the driveway and has not moved." if has_stationary_cars else None

                threading.Thread(
                    target=self._process_ai_vision_and_dispatch,
                    args=(event, frame.copy(), snap_path, stat_note),
                    daemon=True
                ).start()
                    
                if self.camera.settings.recording_mode in ['ai_event', 'continuous']:
                    if self.is_recording_clip:
                        # Existing clip recording is in progress: keep it alive with ongoing detection
                        self.last_active_detection_time = loop_start
                    else:
                        with self.frame_lock:
                            pre_roll = list(self.pre_roll_buffer)
                        post_roll = getattr(self.camera.settings, 'post_roll_seconds', 10)
                        self._record_event_clip_async(event_id, pre_roll, post_roll_seconds=post_roll)

            elapsed = time.time() - loop_start
            sleep_needed = max(0.01, infer_interval - elapsed)
            time.sleep(sleep_needed)

    def get_latest_jpeg(self) -> Optional[bytes]:
        with self.frame_lock:
            return self.latest_jpeg

    def get_snapshot(self) -> Optional[np.ndarray]:
        with self.frame_lock:
            if self.latest_frame is not None:
                return self.latest_frame.copy()
            return None

    def _get_active_decoder_label(self) -> str:
        cam_settings = getattr(self.camera, 'settings', None)
        backend = getattr(cam_settings, 'hw_accel_backend', 'auto') if cam_settings else 'auto'
        if backend == "cpu":
            return "CPU (Software)"
        elif backend == "nvdec":
            return "NVDEC (HW/CUDA)"
        elif backend == "qsv":
            return "Intel QSV (HW)"
        else: # auto
            hw = detect_hardware_capabilities()
            if hw.get("nvidia", {}).get("available"):
                return "NVDEC (HW/CUDA)"
            return "CPU (Software)"

    def start_timelapse(self, interval_seconds: float = 10.0, output_fps: int = 30, duration_minutes: int = 0, title: str = "") -> Dict[str, Any]:
        """Starts an asynchronous time-lapse frame capture session for this camera."""
        with self.timelapse_lock:
            if self.timelapse_active:
                return self.get_timelapse_status()

            interval = max(1.0, float(interval_seconds))
            fps = max(10, min(60, int(output_fps)))
            dur = max(0, int(duration_minutes))
            session_id = f"tl_{uuid.uuid4().hex[:8]}"
            tl_dir = TIMELAPSES_DIR / session_id
            tl_dir.mkdir(parents=True, exist_ok=True)

            self.timelapse_session_id = session_id
            self.timelapse_title = (title or "").strip() or f"{self.camera.name} Time-Lapse"
            self.timelapse_interval = interval
            self.timelapse_output_fps = fps
            self.timelapse_duration_minutes = dur
            self.timelapse_start_time = time.time()
            self.timelapse_last_capture = 0.0  # Triggers immediate capture of frame 1
            self.timelapse_frame_count = 0
            self.timelapse_dir = tl_dir
            self.timelapse_active = True

        return self.get_timelapse_status()

    def stop_timelapse(self, compile_video: bool = True) -> Dict[str, Any]:
        """Stops active time-lapse capture and optionally compiles frames into an H.264 MP4 clip."""
        with self.timelapse_lock:
            if not self.timelapse_active:
                return {"active": False, "status": "idle"}

            self.timelapse_active = False
            session_id = self.timelapse_session_id
            tl_dir = self.timelapse_dir
            frame_count = self.timelapse_frame_count
            output_fps = self.timelapse_output_fps
            title = self.timelapse_title
            start_time = self.timelapse_start_time

            self.timelapse_session_id = None
            self.timelapse_dir = None

        if compile_video and tl_dir and frame_count > 0:
            threading.Thread(
                target=self._compile_timelapse_async,
                args=(session_id, tl_dir, frame_count, output_fps, title, start_time),
                daemon=True
            ).start()
            return {
                "active": False,
                "status": "compiling",
                "session_id": session_id,
                "frame_count": frame_count
            }
        else:
            if tl_dir and tl_dir.exists():
                shutil.rmtree(tl_dir, ignore_errors=True)
            return {
                "active": False,
                "status": "discarded",
                "session_id": session_id,
                "frame_count": 0
            }

    def get_timelapse_status(self) -> Dict[str, Any]:
        elapsed = (time.time() - self.timelapse_start_time) if self.timelapse_active else 0.0
        return {
            "active": self.timelapse_active,
            "session_id": self.timelapse_session_id,
            "title": self.timelapse_title,
            "interval_seconds": self.timelapse_interval,
            "output_fps": self.timelapse_output_fps,
            "duration_minutes": self.timelapse_duration_minutes,
            "frame_count": self.timelapse_frame_count,
            "elapsed_seconds": round(elapsed, 1)
        }

    def _check_timelapse_tick(self, frame: np.ndarray, now: float):
        """Captures full-resolution JPEG frames at the configured time-lapse interval."""
        if self.timelapse_duration_minutes > 0 and (now - self.timelapse_start_time) >= (self.timelapse_duration_minutes * 60):
            self.stop_timelapse(compile_video=True)
            return

        if (now - self.timelapse_last_capture) < self.timelapse_interval:
            return

        with self.timelapse_lock:
            if not self.timelapse_active or not self.timelapse_dir:
                return
            self.timelapse_last_capture = now
            self.timelapse_frame_count += 1
            frame_idx = self.timelapse_frame_count
            out_path = self.timelapse_dir / f"frame_{frame_idx:06d}.jpg"

        frame_copy = frame.copy()
        def _write():
            try:
                cv2.imwrite(str(out_path), frame_copy, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
            except Exception as err:
                print(f"Timelapse frame write error ({self.camera.name}): {err}")

        threading.Thread(target=_write, daemon=True).start()

    def _compile_timelapse_async(self, session_id: str, tl_dir: Path, frame_count: int, output_fps: int, title: str, start_time: float):
        """Compiles captured time-lapse frames into an H.264 MP4 and registers it in the clip archive."""
        try:
            # Allow any in-flight frame write to finish flushing to disk
            time.sleep(0.4)
            jpg_files = sorted(tl_dir.glob("*.jpg"))
            actual_frames = len(jpg_files)
            if actual_frames == 0:
                shutil.rmtree(tl_dir, ignore_errors=True)
                return

            clip_filename = f"{self.camera.id}_{session_id}.mp4"
            snap_filename = f"{self.camera.id}_{session_id}.jpg"
            out_mp4 = RECORDINGS_DIR / clip_filename
            out_snap = SNAPSHOTS_DIR / snap_filename

            # Save representative middle frame as thumbnail snapshot
            mid_frame = jpg_files[len(jpg_files) // 2]
            shutil.copy2(mid_frame, out_snap)

            cmd = [
                "ffmpeg", "-y",
                "-framerate", str(output_fps),
                "-pattern_type", "glob",
                "-i", str(tl_dir / "*.jpg"),
                "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-preset", "veryfast",
                "-crf", "20",
                "-movflags", "+faststart",
                str(out_mp4)
            ]

            res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if res.returncode != 0 or not out_mp4.exists():
                print(f"Timelapse FFmpeg compile error ({self.camera.name}): {res.stderr[-400:]}")
                return

            duration_str = f"{actual_frames / max(1, output_fps):.1f}s"
            event = DetectionEvent(
                id=session_id,
                camera_id=self.camera.id,
                camera_name=self.camera.name,
                timestamp=time.time(),
                objects=[DetectionObject(label="timelapse", confidence=1.0, box=[0.0, 0.0, 0.0, 0.0])],
                snapshot_url=f"/api/snapshots/{snap_filename}",
                video_clip_url=f"/api/recordings/{clip_filename}",
                ai_description=f"Time-Lapse: {title} ({actual_frames} frames @ {output_fps} FPS, {duration_str} clip)",
                threat_level="Safe"
            )
            save_event_to_db(event)
            if self.notification_callback:
                self.notification_callback(event)

            print(f"Timelapse compiled successfully for {self.camera.name}: {clip_filename} ({actual_frames} frames)")
        except Exception as err:
            print(f"Timelapse compilation error ({self.camera.name}): {err}")
        finally:
            shutil.rmtree(tl_dir, ignore_errors=True)

    def get_telemetry(self) -> StreamTelemetry:
        return StreamTelemetry(
            camera_id=self.camera.id,
            fps=self.fps,
            bitrate_kbps=self.bitrate_kbps,
            resolution=self.resolution,
            decoder=self._get_active_decoder_label(),
            ai_latency_ms=self.ai_latency_ms,
            dropped_frames=self.dropped_frames,
            status="online" if self.camera.is_online else "offline",
            timelapse_active=self.timelapse_active,
            timelapse_frames=self.timelapse_frame_count,
            timelapse_interval=self.timelapse_interval,
            timelapse_title=self.timelapse_title
        )
