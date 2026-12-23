import { useCallback, useEffect, useRef, useState } from 'react';
import { getWsUrl, initBackendConfig, apiUrl, authHeaders } from '../config';
import { useMaskCache } from './useMaskCache';

/**
 * WebSocket client for the RotoFox backend.
 *
 * Notable changes from the original implementation:
 *
 * - Masks are decoded once into `ImageBitmap` objects held in a bounded LRU
 *   cache instead of accumulating base64 strings without limit.
 * - `trackedFrames` updates are throttled. Previously every propagated frame
 *   rebuilt the whole array and re-rendered the tree, so the UI degraded
 *   steadily as tracking progressed.
 * - Per-object tracking coverage is recorded, so the timeline can show each
 *   layer separately rather than repeating one identical band per object.
 * - Real upload and extraction progress replaces the previous random animation.
 */

const TRACKED_FRAMES_FLUSH_MS = 250;
const BUSY_RETRIES = 4;
const CONNECTION_LOST = 'Lost the connection to the backend.';

export function useAIEngine() {
  const [isConnected, setIsConnected] = useState(false);
  const [connectionError, setConnectionError] = useState(null);
  const [isTracking, setIsTracking] = useState(false);
  const [maskBitmap, setMaskBitmap] = useState(null);
  const [videoId, setVideoId] = useState(null);
  const [engineBusy, setEngineBusy] = useState(false);
  const [lastError, setLastError] = useState(null);
  const [completedRuns, setCompletedRuns] = useState(0);

  const [progressData, setProgressData] = useState({
    currentFrame: 0,
    totalFrames: 0,
    progress: 0,
  });

  const [uploadProgress, setUploadProgress] = useState({
    phase: 'idle',   // idle | uploading | extracting | initializing
    percent: 0,
    detail: '',
  });

  const [trackedFrames, setTrackedFrames] = useState([]);
  const [objectCoverage, setObjectCoverage] = useState({});   // objId -> frame[]

  const [systemInfo, setSystemInfo] = useState({
    gpu_available: false,
    gpu_name: 'CPU',
    total_vram_gb: null,
    system_ram_gb: null,
    recommended_model: 'tiny',
    active_model: null,
    checkpoints_dir: '',
    is_custom_dir: false,
    models: [],
  });

  const [downloadStatus, setDownloadStatus] = useState({
    model_id: null,
    progress: 0,
    status: 'idle',
    message: '',
  });

  const [exportState, setExportState] = useState({
    status: 'idle',   // idle | rendering | completed | error | cancelled
    progress: 0,
    message: '',
    filePath: '',
    warning: '',
  });

  const wsRef = useRef(null);
  const videoIdRef = useRef(null);
  const masks = useMaskCache();

  // Coverage is mutated per frame during tracking but flushed to state on a
  // timer, keeping React out of the hot path.
  const coverageRef = useRef(new Map());
  const flushTimerRef = useRef(null);

  useEffect(() => { videoIdRef.current = videoId; }, [videoId]);

  const scheduleCoverageFlush = useCallback(() => {
    if (flushTimerRef.current) return;
    flushTimerRef.current = setTimeout(() => {
      flushTimerRef.current = null;
      setTrackedFrames(masks.getTrackedFrames());
      const snapshot = {};
      coverageRef.current.forEach((frames, objId) => {
        snapshot[objId] = Array.from(frames);
      });
      setObjectCoverage(snapshot);
    }, TRACKED_FRAMES_FLUSH_MS);
  }, [masks]);

  const recordCoverage = useCallback((frameIdx, objIds) => {
    if (!Array.isArray(objIds)) return;
    objIds.forEach((objId) => {
      let frames = coverageRef.current.get(objId);
      if (!frames) {
        frames = new Set();
        coverageRef.current.set(objId, frames);
      }
      frames.add(frameIdx);
    });
  }, []);

  // ── Displayed mask ──────────────────────────────────────────────────────
  // Replies arrive late and out of order with seeking, so only the mask of the
  // frame on screen may be painted.
  const displayedFrameRef = useRef(0);
  const requestMaskTimerRef = useRef(null);
  const pendingImportRef = useRef(null);
  // Only the newest upload may set the session or drive the progress overlay.
  const uploadSeqRef = useRef(0);
  const uploadingRef = useRef(false);

  const showMask = useCallback((bitmap) => {
    masks.pin(bitmap);
    setMaskBitmap(bitmap);
  }, [masks]);

  const clearMaskCache = useCallback(() => {
    clearTimeout(requestMaskTimerRef.current);
    masks.clear();
    coverageRef.current.clear();
    setTrackedFrames([]);
    setObjectCoverage({});
    showMask(null);
  }, [masks, showMask]);

  // ── Connection ──────────────────────────────────────────────────────────
  useEffect(() => {
    let socket = null;
    let reconnectTimer = null;
    let reconnectDelay = 1000;
    let busyRetries = 0;
    let mounted = true;

    async function handleMessage(event) {
      let data;
      try {
        data = JSON.parse(event.data);
      } catch {
        console.warn('Ignoring malformed message from backend');
        return;
      }

      switch (data.status) {
        case 'tracking': {
          setProgressData((prev) => ({
            ...prev,
            currentFrame: data.frame,
            progress: data.progress,
          }));
          displayedFrameRef.current = data.frame;
          recordCoverage(data.frame, data.obj_ids);
          const bitmap = await masks.store(data.frame, data.mask_base64);
          if (bitmap !== undefined && displayedFrameRef.current === data.frame) showMask(bitmap);
          scheduleCoverageFlush();
          break;
        }

        case 'completed':
        case 'cancelled':
        case 'tracking_error':
          setIsTracking(false);
          setTrackedFrames(masks.getTrackedFrames());
          scheduleCoverageFlush();
          if (data.status === 'completed') setCompletedRuns((count) => count + 1);
          if (data.status === 'tracking_error') setLastError(data.message || 'Tracking failed.');
          break;

        case 'extract_progress':
          // A superseded extraction keeps reporting; it must not reopen the overlay.
          if (!uploadingRef.current) break;
          setUploadProgress({
            phase: 'extracting',
            percent: data.progress ?? 0,
            detail: `Extracting frame ${data.current} of ${data.total}`,
          });
          break;

        case 'mask_update':
        case 'received': {
          // No session while an import uploads: this answers the previous clip.
          if (!videoIdRef.current) break;
          if (data.cleared) {
            clearMaskCache();
            break;
          }
          const frameIdx = data.frame;

          if (data.removed_object !== undefined) {
            // The masks of every frame may have changed.
            masks.dropBitmaps();
            coverageRef.current.delete(data.removed_object);
            masks.retrack(Array.from(coverageRef.current.values()).flatMap((f) => Array.from(f)));
            const current = displayedFrameRef.current;
            if (frameIdx !== current) showMask(null);
            if (frameIdx !== current || !data.mask_base64) {
              wsRef.current?.send(JSON.stringify({ action: 'get_mask', frame_idx: current }));
            }
          } else if (data.status === 'received') {
            if (!data.mask_base64) {
              coverageRef.current.forEach((frames) => frames.delete(frameIdx));
              masks.untrack(frameIdx);
            } else if (data.prompts_cleared) {
              coverageRef.current.get(data.obj_id)?.delete(frameIdx);
            } else if (data.obj_id !== undefined) {
              recordCoverage(frameIdx, [data.obj_id]);
            }
          }

          const bitmap = await masks.store(frameIdx, data.mask_base64);
          if (bitmap !== undefined && displayedFrameRef.current === frameIdx) showMask(bitmap);
          scheduleCoverageFlush();
          break;
        }

        case 'video_loaded':
          // Everything queued before this reply belonged to the previous clip.
          if (data.video_id === pendingImportRef.current) {
            pendingImportRef.current = null;
            clearMaskCache();
          }
          if (data.frames_count) {
            setProgressData((prev) => ({ ...prev, totalFrames: data.frames_count }));
          }
          break;

        case 'system_info':
          // Only an accepted session answers; a refused one is closed first.
          busyRetries = 0;
          setSystemInfo(data.system_info);
          break;

        case 'download_progress':
          setDownloadStatus({
            model_id: data.model_id,
            progress: data.progress,
            status: 'downloading',
            message: data.total_mb
              ? `Downloading ${data.downloaded_mb} / ${data.total_mb} MB`
              : `Downloading... ${data.progress}%`,
          });
          break;

        case 'download_completed':
          setDownloadStatus({
            model_id: data.model_id,
            progress: 100,
            status: 'completed',
            message: 'Download complete.',
          });
          wsRef.current?.send(JSON.stringify({ action: 'get_system_info' }));
          break;

        case 'download_cancelled':
          setDownloadStatus({
            model_id: data.model_id, progress: 0, status: 'idle', message: 'Download cancelled.',
          });
          wsRef.current?.send(JSON.stringify({ action: 'get_system_info' }));
          break;

        case 'download_error':
          setDownloadStatus({
            model_id: data.model_id,
            progress: 0,
            status: 'error',
            message: data.message || 'Download failed.',
          });
          break;

        case 'model_loaded':
          wsRef.current?.send(JSON.stringify({ action: 'get_system_info' }));
          break;

        case 'export_progress':
          setExportState((prev) => ({
            ...prev,
            status: 'rendering',
            progress: data.progress ?? prev.progress,
            message: data.message || prev.message,
          }));
          break;

        case 'export_warning':
          setExportState((prev) => ({ ...prev, warning: data.message || '' }));
          break;

        case 'export_completed':
          setEngineBusy(false);
          setExportState({
            status: 'completed',
            progress: 100,
            message: 'Project exported successfully.',
            filePath: data.file_path,
            warning: '',
          });
          break;

        case 'export_cancelled':
          setEngineBusy(false);
          setExportState((prev) => ({ ...prev, status: 'cancelled', message: 'Export cancelled.' }));
          break;

        case 'export_error':
          // A refused export gets no engine_ready.
          setEngineBusy(false);
          setExportState((prev) => ({
            ...prev,
            status: 'error',
            message: data.message || 'Export failed.',
          }));
          break;

        case 'engine_ready':
          setEngineBusy(false);
          break;

        case 'error':
          console.error('Backend error:', data.message);
          // onclose retries first and reports only if the refusal persists.
          if (data.code === 'session_in_use') break;
          setLastError(data.message || 'Unknown backend error');
          break;

        default:
          break;
      }
    }

    async function connect() {
      if (!mounted) return;

      await initBackendConfig();
      if (!mounted) return;

      if (wsRef.current) {
        try { wsRef.current.close(); } catch { /* ignore */ }
        wsRef.current = null;
      }

      socket = new WebSocket(getWsUrl());

      socket.onopen = () => {
        wsRef.current = socket;
        setIsConnected(true);
        setConnectionError(null);
        reconnectDelay = 1000;
        socket.send(JSON.stringify({ action: 'get_system_info' }));
        if (videoIdRef.current) {
          socket.send(JSON.stringify({ action: 'set_video_id', video_id: videoIdRef.current }));
        }
      };

      socket.onmessage = (event) => { handleMessage(event); };

      socket.onclose = (event) => {
        if (!mounted) return;
        if (wsRef.current === event.target) wsRef.current = null;
        setIsConnected(false);
        setIsTracking(false);
        setEngineBusy(false);
        // Their terminal messages can no longer arrive.
        setExportState((prev) => (prev.status === 'rendering'
          ? { ...prev, status: 'error', message: CONNECTION_LOST } : prev));
        setDownloadStatus((prev) => (prev.status === 'downloading'
          ? { ...prev, status: 'error', message: CONNECTION_LOST } : prev));

        // 1008 (policy violation) is a deliberate refusal — bad token or blocked
        // origin. Reconnecting in a loop would only hammer the backend.
        if (event.code === 1008) {
          setConnectionError('The backend refused this connection. Restart RotoFox.');
          return;
        }
        // 1013 means another editor holds the session, which is also true just
        // after a window reload, until the backend releases the old socket.
        if (event.code === 1013) {
          if (busyRetries >= BUSY_RETRIES) {
            setConnectionError('Another RotoFox window is already connected to the backend.');
            return;
          }
          reconnectTimer = setTimeout(connect, 1000 * 2 ** busyRetries);
          busyRetries += 1;
          return;
        }

        if (mounted) {
          clearTimeout(reconnectTimer);
          reconnectTimer = setTimeout(() => {
            reconnectDelay = Math.min(reconnectDelay * 2, 10000);
            connect();
          }, reconnectDelay);
        }
      };

      socket.onerror = () => { /* onclose always follows; handled there */ };
    }

    connect();

    return () => {
      mounted = false;
      clearTimeout(reconnectTimer);
      if (flushTimerRef.current) clearTimeout(flushTimerRef.current);
      // `socket`, not wsRef: that is only set once the connection has opened.
      try { socket?.close(); } catch { /* ignore */ }
      wsRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const send = useCallback((payload) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(payload));
      return true;
    }
    console.warn('Backend is not connected; dropping', payload.action);
    return false;
  }, []);

  // ── Prompting ───────────────────────────────────────────────────────────
  const sendClick = useCallback((points, boxes, frameIdx, objId = 1) => {
    // A pending get_mask would be answered after the click and wipe its preview.
    clearTimeout(requestMaskTimerRef.current);
    displayedFrameRef.current = frameIdx;
    send({
      action: 'click',
      frame_idx: frameIdx,
      obj_id: objId,
      points: points.map((p) => [p.x, p.y]),
      labels: points.map((p) => (p.mode === 'add' ? 1 : 0)),
      box: boxes.length > 0
        ? [boxes[0].x1, boxes[0].y1, boxes[0].x2, boxes[0].y2]
        : null,
    });
  }, [send]);

  const startTracking = useCallback((totalFrames, startFrame, reverse = false) => {
    const ok = send({
      action: 'track_forward',
      video_id: videoIdRef.current,
      total_frames: totalFrames,
      start_frame: startFrame,
      reverse,
    });
    if (!ok) return;
    displayedFrameRef.current = startFrame;
    // Or the timeline would jump to the previous run's last frame.
    setProgressData((prev) => ({ ...prev, currentFrame: startFrame, progress: 0 }));
    setIsTracking(true);
  }, [send]);

  const cancelTracking = useCallback(() => {
    send({ action: 'cancel_tracking' });
  }, [send]);

  const clearBackendState = useCallback((frameIdx) => {
    send({ action: 'clear_clicks', frame_idx: frameIdx });
  }, [send]);

  const removeObject = useCallback((objId, frameIdx) => {
    displayedFrameRef.current = frameIdx;
    send({ action: 'remove_object', obj_id: objId, frame_idx: frameIdx });
  }, [send]);

  // ── Masks ───────────────────────────────────────────────────────────────
  const requestMask = useCallback((frameIdx) => {
    displayedFrameRef.current = frameIdx;
    clearTimeout(requestMaskTimerRef.current);
    const cached = masks.get(frameIdx);
    if (cached !== undefined) {
      showMask(cached);
      return;
    }
    // Clear immediately so the previous frame's overlay does not linger over an
    // untracked frame during playback.
    showMask(null);

    requestMaskTimerRef.current = setTimeout(() => {
      send({ action: 'get_mask', frame_idx: frameIdx });
    }, 100);
  }, [masks, send, showMask]);

  // ── Export ──────────────────────────────────────────────────────────────
  const startExport = useCallback((settings) => {
    const show = (status, message) => setExportState({
      status, progress: 0, message, filePath: '', warning: '',
    });
    if (engineBusy) {
      show('error', 'An export is already running.');
      return;
    }
    const ok = send({
      action: 'export',
      video_id: videoIdRef.current,
      format: settings.format,
      type: settings.type,
      bg_color: settings.bg_color,
      export_path: settings.export_path || '',
      resolution: settings.resolution || 'original',
      fps: settings.fps || 'original',
    });
    if (!ok) {
      show('error', 'Not connected to the backend.');
      return;
    }
    show('rendering', 'Preparing export...');
    setEngineBusy(true);
  }, [send, engineBusy]);

  const cancelExport = useCallback(() => { send({ action: 'cancel_export' }); }, [send]);

  const resetExport = useCallback(() => {
    setExportState({ status: 'idle', progress: 0, message: '', filePath: '', warning: '' });
  }, []);

  // ── Upload ──────────────────────────────────────────────────────────────
  /**
   * Upload a video with real byte-level progress.
   *
   * `fetch` cannot report upload progress, which is why the previous UI faked a
   * progress bar with `Math.random()`. XMLHttpRequest can.
   */
  const uploadVideo = useCallback((file) => new Promise((resolve) => {
    uploadSeqRef.current += 1;
    const seq = uploadSeqRef.current;
    const superseded = () => seq !== uploadSeqRef.current;
    uploadingRef.current = true;
    setUploadProgress({ phase: 'uploading', percent: 0, detail: 'Uploading video...' });
    // The previous clip's session ends here, whether or not this upload succeeds.
    setVideoId(null);
    videoIdRef.current = null;
    displayedFrameRef.current = 0;

    const formData = new FormData();
    formData.append('file', file);

    const request = new XMLHttpRequest();
    request.open('POST', apiUrl('/upload'));

    const headers = authHeaders();
    Object.entries(headers).forEach(([key, value]) => request.setRequestHeader(key, value));

    request.upload.onprogress = (event) => {
      if (!event.lengthComputable || superseded()) return;
      setUploadProgress({
        phase: 'uploading',
        percent: Math.round((event.loaded / event.total) * 100),
        detail: `Uploading ${(event.loaded / 1024 ** 2).toFixed(0)} / ${(event.total / 1024 ** 2).toFixed(0)} MB`,
      });
    };

    request.upload.onload = () => {
      if (superseded()) return;
      setUploadProgress({ phase: 'extracting', percent: 0, detail: 'Extracting frames...' });
    };

    request.onload = () => {
      let data = null;
      try { data = JSON.parse(request.responseText); } catch { /* handled below */ }

      if (superseded()) {
        // The backend loaded this older clip on its way out; load the newest again.
        if (data?.status === 'success' && videoIdRef.current) {
          send({ action: 'set_video_id', video_id: videoIdRef.current });
        }
        resolve(null);
        return;
      }
      uploadingRef.current = false;

      if (request.status >= 400 || !data || data.status !== 'success') {
        const message = data?.message || data?.detail || `Upload failed (HTTP ${request.status})`;
        setUploadProgress({ phase: 'idle', percent: 0, detail: '' });
        setLastError(message);
        resolve(null);
        return;
      }

      setUploadProgress({ phase: 'initializing', percent: 100, detail: 'Initializing SAM 2...' });
      setVideoId(data.video_id);
      videoIdRef.current = data.video_id;
      pendingImportRef.current = data.video_id;
      setProgressData((prev) => ({ ...prev, totalFrames: data.frames_count }));
      send({ action: 'set_video_id', video_id: data.video_id });

      if (data.warning) setLastError(data.warning);
      setTimeout(() => {
        if (!superseded()) setUploadProgress({ phase: 'idle', percent: 0, detail: '' });
      }, 400);
      resolve(data);
    };

    request.onerror = () => {
      if (superseded()) {
        resolve(null);
        return;
      }
      uploadingRef.current = false;
      setUploadProgress({ phase: 'idle', percent: 0, detail: '' });
      setLastError('Could not reach the backend. Is it still running?');
      resolve(null);
    };

    request.send(formData);
  }), [send]);

  // ── Model hub ───────────────────────────────────────────────────────────
  const getSystemInfo = useCallback(() => { send({ action: 'get_system_info' }); }, [send]);

  const downloadModel = useCallback((modelId) => {
    const ok = send({ action: 'download_model', model_id: modelId });
    setDownloadStatus({
      model_id: modelId,
      progress: 0,
      status: ok ? 'downloading' : 'error',
      message: ok ? 'Starting download...' : 'Not connected to the backend.',
    });
  }, [send]);

  const cancelDownload = useCallback(() => { send({ action: 'cancel_download' }); }, [send]);

  const loadModel = useCallback((modelId) => {
    send({ action: 'load_model', model_id: modelId });
  }, [send]);

  const resetDownloadStatus = useCallback(() => {
    setDownloadStatus({ model_id: null, progress: 0, status: 'idle', message: '' });
  }, []);

  const setCheckpointsDir = useCallback((dir) => {
    send({ action: 'set_checkpoints_dir', checkpoints_dir: dir });
  }, [send]);

  const openDirectory = useCallback((path = '') => {
    send({ action: 'open_directory', directory: path });
  }, [send]);

  const dismissError = useCallback(() => setLastError(null), []);

  return {
    isConnected,
    connectionError,
    isTracking,
    engineBusy,
    lastError,
    dismissError,
    reportError: setLastError,
    completedRuns,
    maskBitmap,
    progressData,
    uploadProgress,
    trackedFrames,
    objectCoverage,
    videoId,

    sendClick,
    startTracking,
    cancelTracking,
    clearBackendState,
    removeObject,
    requestMask,
    clearMaskCache,
    uploadVideo,

    exportState,
    startExport,
    cancelExport,
    resetExport,

    systemInfo,
    downloadStatus,
    getSystemInfo,
    downloadModel,
    cancelDownload,
    loadModel,
    resetDownloadStatus,
    setCheckpointsDir,
    openDirectory,
  };
}
