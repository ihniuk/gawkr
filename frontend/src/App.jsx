import React, { useState, useEffect, useRef } from 'react';
import Navbar from './components/Navbar';
import CameraGrid from './components/CameraGrid';
import ContextMenu from './components/ContextMenu';
import DiscoveryModal from './components/DiscoveryModal';
import ZoneEditorModal from './components/ZoneEditorModal';
import CameraSettingsModal from './components/CameraSettingsModal';
import TelemetryModal from './components/TelemetryModal';
import EventDrawer from './components/EventDrawer';
import LoginModal from './components/LoginModal';
import VideoPlaybackModal from './components/VideoPlaybackModal';
import ClipReviewPage from './components/ClipReviewPage';
import ControlPanel from './components/ControlPanel';
import DailyBriefingPage from './components/DailyBriefingPage';
import TimelapseModal from './components/TimelapseModal';
import { api, authStorage } from './api/client';
import { NvrWebSocket } from './api/ws';
import { ShieldAlert, CheckCircle, Bell, X, Shield, Lock, Smartphone, Zap } from 'lucide-react';

export default function App() {
  const [user, setUser] = useState(() => authStorage.getUser());
  const [cameras, setCameras] = useState([]);
  const [telemetryMap, setTelemetryMap] = useState({});
  const [events, setEvents] = useState([]);
  const [drawerAlerts, setDrawerAlerts] = useState([]);
  const [layout, setLayout] = useState('auto');
  const [focusedCameraId, setFocusedCameraId] = useState(null);
  const [showVignette, setShowVignette] = useState(() => {
    const saved = localStorage.getItem('gawkr_show_vignette');
    return saved === null ? true : saved === 'true';
  });
  const [currentTab, setCurrentTab] = useState('live'); // 'live' or 'clips'

  const handleToggleVignette = () => {
    setShowVignette(prev => {
      const next = !prev;
      localStorage.setItem('gawkr_show_vignette', String(next));
      return next;
    });
  };

  const handleLayoutChange = (newLayout) => {
    setLayout(newLayout);
    setFocusedCameraId(null);
  };
  
  // Modals & Drawers state
  const [controlPanelTab, setControlPanelTab] = useState('cameras');
  const [isDiscoveryOpen, setIsDiscoveryOpen] = useState(false);
  const [isEventDrawerOpen, setIsEventDrawerOpen] = useState(false);
  const [isLoginOpen, setIsLoginOpen] = useState(false);
  const [activeZoneModalCamera, setActiveZoneModalCamera] = useState(null);
  const [activeSettingsCamera, setActiveSettingsCamera] = useState(null);
  const [activeTelemetryCamera, setActiveTelemetryCamera] = useState(null);
  const [activeTimelapseCamera, setActiveTimelapseCamera] = useState(null);
  const [activePlaybackEvent, setActivePlaybackEvent] = useState(null);
  const [memoryInitialData, setMemoryInitialData] = useState(null);
  
  // Right Click Context Menu
  const [contextMenu, setContextMenu] = useState({
    isOpen: false,
    x: 0,
    y: 0,
    camera: null
  });

  // Toast Notification state
  const [activeToast, setActiveToast] = useState(null);
  const toastTimeoutRef = useRef(null);

  // Initial load
  const loadInitialData = async () => {
    try {
      if (!authStorage.getToken()) {
        setUser(null);
        return;
      }

      const camList = await api.getCameras();
      setCameras(camList);

      const recentEvents = await api.getEvents(250);
      setEvents(recentEvents);
      const clearedAt = Number(localStorage.getItem('nvr_drawer_cleared_at') || 0);
      setDrawerAlerts(recentEvents.filter(e => (e.timestamp * 1000) > clearedAt));
    } catch (err) {
      console.error("Initial load error:", err);
      if (err.message === 'Unauthorized') {
        setUser(null);
      }
    }
  };

  useEffect(() => {
    // 1. Check for single sign-on parameters from Android APK URL or Native Bridge
    const params = new URLSearchParams(window.location.search);
    const urlToken = params.get('auth_token') || params.get('token');
    const urlUser = params.get('user');
    const urlRole = params.get('role');

    if (urlToken) {
      authStorage.setToken(urlToken);
      const userData = { username: urlUser || 'admin', role: urlRole || 'admin' };
      authStorage.setUser(userData);
      setUser(userData);
      // Clean query params from URL without page reload
      window.history.replaceState({}, document.title, window.location.pathname);
    } else if (window.GawkrBridge && typeof window.GawkrBridge.getAuthToken === 'function') {
      try {
        const bToken = window.GawkrBridge.getAuthToken();
        const bUser = window.GawkrBridge.getUsername();
        const bRole = window.GawkrBridge.getRole();
        if (bToken) {
          authStorage.setToken(bToken);
          const userData = { username: bUser || 'admin', role: bRole || 'admin' };
          authStorage.setUser(userData);
          setUser(userData);
        }
      } catch (e) {
        console.warn("GawkrBridge lookup:", e);
      }
    }

    loadInitialData();

    // Listen for auth expiration with seamless silent re-auth
    const handleAuthExpired = async () => {
      // 1. Check native Android bridge for saved password
      if (typeof window !== 'undefined' && window.GawkrBridge && typeof window.GawkrBridge.getSavedPassword === 'function') {
        try {
          const u = window.GawkrBridge.getUsername() || 'admin';
          const p = window.GawkrBridge.getSavedPassword();
          if (p) {
            const res = await api.login(u, p);
            setUser({ username: res.username, role: res.role });
            loadInitialData();
            return;
          }
        } catch (e) {}
      }
      // 2. Check localStorage saved credentials
      try {
        const saved = localStorage.getItem('gawkr_saved_creds');
        if (saved) {
          const { username, password } = JSON.parse(saved);
          if (username && password) {
            const res = await api.login(username, password);
            setUser({ username: res.username, role: res.role });
            loadInitialData();
            return;
          }
        }
      } catch (e) {}
      setUser(null);
      setIsLoginOpen(true);
    };
    window.addEventListener('auth_expired', handleAuthExpired);

    // Setup WebSocket for Real-Time AI Alerts and Live Telemetry
    const wsClient = new NvrWebSocket((msg) => {
      if (msg.type === 'DETECTION_ALERT' && msg.event) {
        setEvents(prev => {
          const existingIdx = prev.findIndex(e => e.id === msg.event.id);
          if (existingIdx >= 0) {
            const next = [...prev];
            next[existingIdx] = { ...next[existingIdx], ...msg.event };
            return next;
          }
          return [msg.event, ...prev.slice(0, 99)];
        });

        setDrawerAlerts(prev => {
          const existingIdx = prev.findIndex(e => e.id === msg.event.id);
          if (existingIdx >= 0) {
            const next = [...prev];
            next[existingIdx] = { ...next[existingIdx], ...msg.event };
            return next;
          }
          return [msg.event, ...prev.slice(0, 49)];
        });

        // If the playback modal is viewing this event, update it live as soon as the clip is encoded!
        setActivePlaybackEvent(current => {
          if (current && current.id === msg.event.id) {
            return { ...current, ...msg.event };
          }
          return current;
        });

        triggerToastNotification(msg.event);
      } else if (msg.type === 'TELEMETRY_UPDATE' && msg.telemetry) {
        setTelemetryMap(prev => ({
          ...prev,
          [msg.telemetry.camera_id]: msg.telemetry
        }));
      }
    });

    wsClient.connect();
    return () => wsClient.disconnect();
  }, []);

  const triggerToastNotification = (event) => {
    if (toastTimeoutRef.current) clearTimeout(toastTimeoutRef.current);
    setActiveToast(event);
    toastTimeoutRef.current = setTimeout(() => {
      setActiveToast(null);
    }, 6000);
  };

  // Context Menu Handlers
  const handleOpenContextMenu = (x, y, camera) => {
    setContextMenu({ isOpen: true, x, y, camera });
  };

  const handleCloseContextMenu = () => {
    setContextMenu({ isOpen: false, x: 0, y: 0, camera: null });
  };

  const handleTakeSnapshot = async (cam) => {
    try {
      try {
        await api.saveCameraSnapshot(cam.id);
      } catch (e) {
        console.warn("Could not save snapshot event to database:", e);
      }
      const snapUrl = await api.captureSnapshot(cam.id);
      const a = document.createElement('a');
      a.href = snapUrl;
      a.download = `Snapshot_${cam.name.replace(/\s+/g, '_')}_${Date.now()}.jpg`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
    } catch (err) {
      alert("Snapshot failed: " + err.message);
    }
  };

  const handleToggleRecording = async (cam) => {
    const nextMode = cam.settings?.recording_mode === 'continuous' ? 'ai_event' : 
                     cam.settings?.recording_mode === 'ai_event' ? 'disabled' : 'continuous';
    try {
      const updated = await api.updateCamera(cam.id, {
        settings: { ...cam.settings, recording_mode: nextMode }
      });
      setCameras(cameras.map(c => c.id === cam.id ? updated : c));
    } catch (err) {
      alert("Failed to toggle recording: " + err.message);
    }
  };

  const handleRestartStream = async (cam) => {
    try {
      await api.restartCamera(cam.id);
      // Reload camera list
      const camList = await api.getCameras();
      setCameras(camList);
    } catch (err) {
      alert("Failed to restart stream: " + err.message);
    }
  };

  const handleTriggerTestAlert = async (cam) => {
    try {
      const res = await api.triggerTestAlert(cam.id);
      if (res && res.event) {
        setEvents(prev => [res.event, ...prev.slice(0, 49)]);
        triggerToastNotification(res.event);
      }
    } catch (err) {
      alert("Failed to trigger test alert: " + err.message);
    }
  };

  const handleTimelapseStatusChange = (cameraId, statusRes) => {
    setTelemetryMap(prev => ({
      ...prev,
      [cameraId]: {
        ...(prev[cameraId] || { camera_id: cameraId }),
        timelapse_active: Boolean(statusRes?.active),
        timelapse_frames: statusRes?.frame_count ?? 0,
        timelapse_interval: statusRes?.interval_seconds ?? prev[cameraId]?.timelapse_interval ?? 0,
        timelapse_title: statusRes?.title ?? prev[cameraId]?.timelapse_title
      }
    }));
  };

  const handleStartTimelapse = async (cam) => {
    try {
      const res = await api.startTimelapse(cam.id, {
        interval_seconds: cam.settings?.timelapse_interval_seconds ?? 10,
        output_fps: cam.settings?.timelapse_output_fps ?? 30,
        duration_minutes: cam.settings?.timelapse_duration_minutes ?? 0,
        title: `${cam.name} Time-Lapse`
      });
      handleTimelapseStatusChange(cam.id, res);
    } catch (err) {
      alert("Failed to start time-lapse: " + err.message);
    }
  };

  const handleStopTimelapse = async (cam) => {
    try {
      const res = await api.stopTimelapse(cam.id, true);
      handleTimelapseStatusChange(cam.id, res);
    } catch (err) {
      alert("Failed to stop time-lapse: " + err.message);
    }
  };

  const handleDeleteEvent = async (eventId) => {
    try {
      await api.deleteEvent(eventId);
      setEvents(events.filter(e => e.id !== eventId));
    } catch (err) {
      alert("Failed to delete event: " + err.message);
    }
  };

  const handleClearDrawerAlerts = () => {
    setDrawerAlerts([]);
    localStorage.setItem('nvr_drawer_cleared_at', Date.now().toString());
  };

  const handleDeleteCamera = async (cam) => {
    if (window.confirm(`Are you sure you want to remove ${cam.name}?`)) {
      try {
        await api.deleteCamera(cam.id);
        setCameras(cameras.filter(c => c.id !== cam.id));
      } catch (err) {
        alert("Failed to delete camera: " + err.message);
      }
    }
  };

  const handleCameraUpdated = (updatedCam) => {
    setCameras(cameras.map(c => c.id === updatedCam.id ? updatedCam : c));
  };

  const handleCameraAdded = (newCam) => {
    setCameras([...cameras, newCam]);
  };

  const handleLogout = () => {
    authStorage.clearToken();
    authStorage.clearUser();
    setUser(null);
    setIsLoginOpen(true);
  };

  const handleTabChange = (newTab) => {
    setCurrentTab(newTab);
    if (newTab === 'clips') {
      api.getEvents(250).then(evts => setEvents(evts)).catch(() => {});
    }
  };

  // State for standalone login screen with Save Password / Quick Login
  const [savedCreds, setSavedCreds] = useState(() => {
    try {
      const s = localStorage.getItem('gawkr_saved_creds');
      return s ? JSON.parse(s) : null;
    } catch {
      return null;
    }
  });
  const [rememberMe, setRememberMe] = useState(true);
  const [loginUsername, setLoginUsername] = useState(() => {
    try {
      const s = localStorage.getItem('gawkr_saved_creds');
      if (s) return JSON.parse(s).username || 'admin';
    } catch {}
    return 'admin';
  });
  const [loginPassword, setLoginPassword] = useState(() => {
    try {
      const s = localStorage.getItem('gawkr_saved_creds');
      if (s) return JSON.parse(s).password || '';
    } catch {}
    return '';
  });
  const [loginError, setLoginError] = useState('');
  const [isLoggingIn, setIsLoggingIn] = useState(false);

  const handleInlineLogin = async (e, customUser, customPass) => {
    if (e) e.preventDefault();
    const u = customUser || loginUsername;
    const p = customPass !== undefined ? customPass : loginPassword;

    setIsLoggingIn(true);
    setLoginError('');
    try {
      const res = await api.login(u, p);
      if (rememberMe) {
        localStorage.setItem('gawkr_saved_creds', JSON.stringify({ username: u, password: p }));
        setSavedCreds({ username: u, password: p });
      } else {
        localStorage.removeItem('gawkr_saved_creds');
        setSavedCreds(null);
      }
      setUser({ username: res.username, role: res.role });
      loadInitialData();
    } catch (err) {
      setLoginError(err.message || 'Invalid username or password');
    } finally {
      setIsLoggingIn(false);
    }
  };

  const isAdmin = user?.role === 'admin';

  // If user is not authenticated, render ONLY the dedicated login page - no navigation or camera shell
  if (!user) {
    return (
      <div style={{
        minHeight: '100vh',
        background: 'var(--bg-main, #0a0d14)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: '20px'
      }}>
        <div className="glass-panel" style={{
          maxWidth: '420px',
          width: '100%',
          padding: '36px 28px',
          borderRadius: '16px',
          boxShadow: '0 20px 50px rgba(0,0,0,0.6)'
        }}>
          {/* Header */}
          <div style={{ textAlign: 'center', marginBottom: '24px' }}>
            <div style={{
              width: '60px',
              height: '60px',
              borderRadius: '16px',
              background: 'linear-gradient(135deg, rgba(6, 182, 212, 0.25) 0%, rgba(16, 185, 129, 0.25) 100%)',
              border: '1px solid rgba(6, 182, 212, 0.4)',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              margin: '0 auto 14px'
            }}>
              <Shield size={30} color="var(--accent-cyan)" />
            </div>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: '8px' }}>
              <span style={{ fontWeight: 800, fontSize: '1.5rem', letterSpacing: '-0.02em' }}>
                GAWK<span style={{ color: 'var(--accent-cyan)' }}>R</span>
              </span>
              <span style={{
                fontSize: '0.65rem',
                fontWeight: 700,
                fontFamily: 'var(--font-mono)',
                background: 'rgba(6, 182, 212, 0.15)',
                color: 'var(--accent-cyan)',
                border: '1px solid rgba(6, 182, 212, 0.3)',
                padding: '2px 6px',
                borderRadius: '4px'
              }}>
                AI NVR
              </span>
            </div>
            <p style={{ fontSize: '0.80rem', color: 'var(--text-muted)', marginTop: '6px', marginBottom: 0 }}>
              Autonomous AI Surveillance &amp; Perimeter Defense
            </p>
          </div>

          {/* Quick Sign In Shortcut if Saved Credentials Exist */}
          {savedCreds && (
            <div style={{
              marginBottom: '18px',
              padding: '12px 14px',
              background: 'rgba(6, 182, 212, 0.1)',
              border: '1px solid rgba(6, 182, 212, 0.25)',
              borderRadius: '10px',
              display: 'flex',
              flexDirection: 'column',
              gap: '8px'
            }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <span style={{ fontSize: '0.78rem', fontWeight: 600, color: 'var(--accent-cyan)' }}>
                  Saved Login Found
                </span>
                <button
                  type="button"
                  onClick={() => {
                    localStorage.removeItem('gawkr_saved_creds');
                    setSavedCreds(null);
                    setLoginPassword('');
                  }}
                  style={{
                    background: 'transparent',
                    border: 'none',
                    color: 'var(--text-muted)',
                    fontSize: '0.70rem',
                    cursor: 'pointer',
                    textDecoration: 'underline'
                  }}
                >
                  Forget
                </button>
              </div>
              <button
                type="button"
                className="btn-primary"
                disabled={isLoggingIn}
                onClick={() => handleInlineLogin(null, savedCreds.username, savedCreds.password)}
                style={{
                  width: '100%',
                  padding: '9px',
                  fontSize: '0.84rem',
                  fontWeight: 700,
                  justifyContent: 'center',
                  background: 'linear-gradient(135deg, rgba(6, 182, 212, 0.8) 0%, rgba(16, 185, 129, 0.8) 100%)'
                }}
              >
                <Zap size={14} /> Quick Sign In as @{savedCreds.username}
              </button>
            </div>
          )}

          {/* Login Form */}
          <form onSubmit={handleInlineLogin}>
            <div style={{ marginBottom: '14px' }}>
              <label htmlFor="login_username" style={{ fontSize: '0.74rem', color: 'var(--text-muted)', display: 'block', marginBottom: '6px', fontWeight: 600 }}>
                USERNAME
              </label>
              <input
                id="login_username"
                name="username"
                type="text"
                autoComplete="username"
                className="glass-input"
                style={{ width: '100%', padding: '10px 14px', fontSize: '0.88rem' }}
                placeholder="admin"
                value={loginUsername}
                onChange={(e) => setLoginUsername(e.target.value)}
                required
              />
            </div>

            <div style={{ marginBottom: '14px' }}>
              <label htmlFor="login_password" style={{ fontSize: '0.74rem', color: 'var(--text-muted)', display: 'block', marginBottom: '6px', fontWeight: 600 }}>
                PASSWORD
              </label>
              <input
                id="login_password"
                name="password"
                type="password"
                autoComplete="current-password"
                className="glass-input"
                style={{ width: '100%', padding: '10px 14px', fontSize: '0.88rem' }}
                placeholder="••••••••"
                value={loginPassword}
                onChange={(e) => setLoginPassword(e.target.value)}
                required
              />
            </div>

            {/* Remember Me / Save Password */}
            <label style={{
              display: 'flex',
              alignItems: 'center',
              gap: '8px',
              cursor: 'pointer',
              marginBottom: '16px',
              fontSize: '0.78rem',
              color: 'var(--text-muted)'
            }}>
              <input
                type="checkbox"
                checked={rememberMe}
                onChange={(e) => setRememberMe(e.target.checked)}
                style={{ accentColor: 'var(--accent-cyan)' }}
              />
              <span>Remember login on this device</span>
            </label>

            {loginError && (
              <div style={{
                padding: '8px 12px',
                borderRadius: '8px',
                background: 'rgba(239, 68, 68, 0.15)',
                border: '1px solid rgba(239, 68, 68, 0.3)',
                color: 'var(--accent-rose)',
                fontSize: '0.80rem',
                marginBottom: '16px',
                textAlign: 'center'
              }}>
                {loginError}
              </div>
            )}

            <button
              type="submit"
              className="btn-primary"
              disabled={isLoggingIn}
              style={{
                width: '100%',
                padding: '12px',
                fontSize: '0.90rem',
                fontWeight: 700,
                justifyContent: 'center',
                opacity: isLoggingIn ? 0.7 : 1
              }}
            >
              <Lock size={16} /> {isLoggingIn ? 'Authenticating…' : 'Sign In to Dashboard'}
            </button>
          </form>
        </div>
      </div>
    );
  }


  const handleAddToMemoryFromEvent = (evt) => {
    setActivePlaybackEvent(null);
    setMemoryInitialData({
      image_url: evt.snapshot_url,
      name: evt.ai_description && !evt.ai_description.startsWith('AI') && !evt.ai_description.startsWith('Gemini') ? evt.ai_description.slice(0, 32) : '',
      threat_bias: evt.threat_level || 'Safe'
    });
    setCurrentTab('control_panel');
  };

  return (
    <div style={{ minHeight: '100vh', display: 'flex', flexDirection: 'column' }}>
      {/* Top Navbar */}
      <Navbar
        user={user}
        layout={layout}
        setLayout={handleLayoutChange}
        showVignette={showVignette}
        onToggleVignette={handleToggleVignette}
        currentTab={currentTab}
        setCurrentTab={handleTabChange}
        alertCount={drawerAlerts.length}
        onOpenDiscovery={() => {
          setControlPanelTab('cameras');
          setCurrentTab('control_panel');
        }}
        onOpenEvents={() => setIsEventDrawerOpen(true)}
        onOpenLogin={() => setIsLoginOpen(true)}
        onLogout={handleLogout}
      />

      {/* Main Content Area: Live Surveillance Matrix vs Clip Review & Timeline vs Control Panel */}
      <main style={{ flex: 1, display: 'flex' }}>
        {currentTab === 'live' && (
          <CameraGrid
            cameras={cameras}
            telemetryMap={telemetryMap}
            layout={layout}
            focusedCameraId={focusedCameraId}
            onFocusCamera={setFocusedCameraId}
            showVignette={showVignette}
            isAdmin={isAdmin}
            onContextMenu={handleOpenContextMenu}
            onTakeSnapshot={handleTakeSnapshot}
            onOpenTelemetry={(cam) => setActiveTelemetryCamera(cam)}
            onOpenZones={(cam) => setActiveZoneModalCamera(cam)}
            onOpenAiSettings={(cam) => setActiveSettingsCamera(cam)}
            onOpenDiscovery={() => {
              setControlPanelTab('cameras');
              setCurrentTab('control_panel');
            }}
          />
        )}
        {currentTab === 'clips' && (
          <ClipReviewPage
            events={events}
            cameras={cameras}
            isAdmin={isAdmin}
            onPlayEvent={(evt) => setActivePlaybackEvent(evt)}
            onDeleteEvent={handleDeleteEvent}
            onRefreshEvents={loadInitialData}
            onAddToMemory={handleAddToMemoryFromEvent}
          />
        )}
        {currentTab === 'control_panel' && (
          <ControlPanel
            isAdmin={isAdmin}
            currentUser={user}
            initialTab={controlPanelTab}
            onTabChange={setControlPanelTab}
            initialMemoryData={memoryInitialData}
            onClearInitialMemoryData={() => setMemoryInitialData(null)}
            cameras={cameras}
            onCameraAdded={handleCameraAdded}
            onRefreshCameras={loadInitialData}
            onOpenAiSettings={(cam) => setActiveSettingsCamera(cam)}
          />
        )}
        {currentTab === 'briefing' && (
          <DailyBriefingPage isAdmin={isAdmin} />
        )}
      </main>

      {/* Right-Click Context Menu */}
      {contextMenu.isOpen && contextMenu.camera && (
        <ContextMenu
          x={contextMenu.x}
          y={contextMenu.y}
          camera={contextMenu.camera}
          telemetry={telemetryMap[contextMenu.camera.id]}
          isAdmin={isAdmin}
          onClose={handleCloseContextMenu}
          onTakeSnapshot={handleTakeSnapshot}
          onOpenZones={(cam) => setActiveZoneModalCamera(cam)}
          onOpenAiSettings={(cam) => setActiveSettingsCamera(cam)}
          onToggleRecording={handleToggleRecording}
          onRestartStream={handleRestartStream}
          onTriggerTestAlert={handleTriggerTestAlert}
          onStartTimelapse={handleStartTimelapse}
          onOpenTimelapse={(cam) => setActiveTimelapseCamera(cam)}
          onStopTimelapse={handleStopTimelapse}
          onOpenSettings={(cam) => setActiveSettingsCamera(cam)}
          onOpenTelemetry={(cam) => setActiveTelemetryCamera(cam)}
          onDeleteCamera={handleDeleteCamera}
        />
      )}

      {/* Discovery Modal */}
      {isDiscoveryOpen && (
        <DiscoveryModal
          onClose={() => setIsDiscoveryOpen(false)}
          onCameraAdded={handleCameraAdded}
        />
      )}

      {/* Detection Zone / Tripwire Editor Modal */}
      {activeZoneModalCamera && (
        <ZoneEditorModal
          camera={activeZoneModalCamera}
          onClose={() => setActiveZoneModalCamera(null)}
          onSaveSuccess={handleCameraUpdated}
        />
      )}

      {/* Camera & AI Configuration Modal */}
      {activeSettingsCamera && (
        <CameraSettingsModal
          camera={activeSettingsCamera}
          onClose={() => setActiveSettingsCamera(null)}
          onSaveSuccess={handleCameraUpdated}
        />
      )}

      {/* Telemetry Diagnostics Modal */}
      {activeTelemetryCamera && (
        <TelemetryModal
          camera={activeTelemetryCamera}
          telemetry={telemetryMap[activeTelemetryCamera.id]}
          onClose={() => setActiveTelemetryCamera(null)}
        />
      )}

      {/* Time-Lapse Modal */}
      {activeTimelapseCamera && (
        <TimelapseModal
          camera={activeTimelapseCamera}
          telemetry={telemetryMap[activeTimelapseCamera.id]}
          onClose={() => setActiveTimelapseCamera(null)}
          onStatusChange={handleTimelapseStatusChange}
          onCameraUpdated={handleCameraUpdated}
        />
      )}

      {/* Side Events Drawer */}
      <EventDrawer
        isOpen={isEventDrawerOpen}
        onClose={() => setIsEventDrawerOpen(false)}
        events={drawerAlerts}
        onSelectEvent={(evt) => {
          setActivePlaybackEvent(evt);
        }}
        onClearEvents={handleClearDrawerAlerts}
      />

      {/* Video & Snapshot Playback Modal */}
      {activePlaybackEvent && (
        <VideoPlaybackModal
          event={activePlaybackEvent}
          onClose={() => setActivePlaybackEvent(null)}
          onAddToMemory={handleAddToMemoryFromEvent}
        />
      )}

      {/* Login / RBAC Modal */}
      <LoginModal
        isOpen={isLoginOpen}
        onClose={() => setIsLoginOpen(false)}
        onLoginSuccess={(userData) => {
          setUser(userData);
          loadInitialData();
        }}
      />

      {/* Real-time Toast Notification Banner */}
      {activeToast && (
        <div className="toast-notification">
          {activeToast.snapshot_url && (
            <img 
              src={activeToast.snapshot_url} 
              alt="Snapshot" 
              style={{ width: '60px', height: '40px', borderRadius: '6px', objectFit: 'cover' }} 
            />
          )}
          <div 
            style={{ flex: 1, cursor: 'pointer' }}
            onClick={() => setActivePlaybackEvent(activeToast)}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: '6px', color: activeToast.objects?.[0]?.label === 'timelapse' ? '#c084fc' : 'var(--accent-cyan)', fontWeight: 700, fontSize: '0.84rem' }}>
              <ShieldAlert size={15} /> {activeToast.objects?.[0]?.label === 'timelapse' ? 'Time-Lapse Compiled!' : `AI Alert: ${activeToast.objects?.[0]?.label?.toUpperCase() || 'OBJECT'}`}
            </div>
            <div style={{ fontSize: '0.78rem', color: 'var(--text-muted)' }}>
              {activeToast.objects?.[0]?.label === 'timelapse' ? 'Ready at' : 'Detected at'} <strong>{activeToast.camera_name}</strong> • <em>Click to Inspect Clip</em>
            </div>
          </div>
          <button 
            onClick={() => setActiveToast(null)}
            className="btn-glass" 
            style={{ padding: '4px', border: 'none' }}
          >
            <X size={14} />
          </button>
        </div>
      )}
    </div>
  );
}
