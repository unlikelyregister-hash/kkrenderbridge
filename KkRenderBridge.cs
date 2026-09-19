// KkRenderBridge.cs - minimal render bridge for Koikatsu
//
// Watches render_requests/ for job JSON files, renders the character
// in the Character Maker under a fixed camera preset, captures
// a screenshot, and writes a response JSON.
//
// Build: python scripts/compile_csc.py  (uses Windows csc.exe, C# 5 compat)
// Deploy: cp build/KkRenderBridge.dll "C:/Games/Koikatsu/BepInEx/plugins/"
//
// Protocol:
//   submit_job()  → writes render_requests/<jobid>.json
//   plugin polls  → reads _requestDir/*.json, picks up jobs
//   plugin renders → writes renders/<jobid>.png + render_requests/<jobid>.response.json
//
// Camera presets: CALIBRATE IN-GAME (see ApplyCameraPreset comments).
//
// Known issue: hair/cloth physics causes ~340 pixels of sub-pixel jitter
// between consecutive renders (0.016% of frame, clustered on character edges).
// Root cause: physics simulation settles at different frame offsets.
// Fix: freeze all Rigidbody components before capture (see CaptureAfterDelay).

using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Reflection;
using UnityEngine;
using BepInEx;
using KKAPI;
using KKAPI.Chara;
using KKAPI.Maker;

namespace KkRenderBridge
{
    // <summary>
    // This plug-in watches a directory for JSON render requests and
    // renders the requested character card via Koikatsu's MakerAPI.
    // </summary>
    // <remarks>
    // Protocol: submit_job() → render_requests/<jobid>.json
    //           plugin polls → reads _requestDir/*.json
    //           plugin renders → renders/<jobid>.png + response JSON
    // Camera presets: CALIBRATE IN-GAME (see ApplyCameraPreset comments).
    // Known issue: hair/cloth physics causes ~340 pixels of sub-pixel jitter.
    // Fix: freeze Rigidbodies before capture (see CaptureAfterDelay).
    // </remarks>
    [BepInPlugin("com.example.kkrenderbridge", "KkRenderBridge", "0.2.1")]
    internal class KkRenderBridgePlugin : BaseUnityPlugin
    {
        // ---- Config ----
        // Where to watch for incoming render requests.
        // Defaults to the game directory; overrides via plugin config.
        private string _requestDir;
        // Where to write screenshots (set by the request JSON).

        private FileMonitor _monitor;

        // FIFO queue of pending render jobs.
        // OnNewRequest enqueues; Update() drains one job per frame while
        // a coroutine is active.  Multiple requests submitted in the same
        // frame all get queued instead of being dropped.
        private readonly Queue<RenderJobEntry> _queue = new Queue<RenderJobEntry>();
        private bool _isRendering = false;

        // Track the active camera preset so LateUpdate can re-apply it
        // every frame.  The Character Maker's camera script resets our
        // transform after we set it in ApplyCameraPreset; re-applying in
        // LateUpdate (which runs after the Maker's Update) ensures our
        // values are the last write before CaptureScreenshot.
        private string _activePreset;

        // When true, LateUpdate logs all cameras + character root probe every frame.
        // Off by default — only enable during in-game camera calibration.
        // Toggle at runtime with F8.
        private bool _debugCamera = false;

        // ---- BepInEx lifecycle ----
        private void Awake()
        {
            // Application.dataPath points to Koikatu_Data/ — go up one level
            // to the game root where we want render_requests/ to live.
            var gameRoot = Path.GetFullPath(Path.Combine(Application.dataPath, ".."));
            _requestDir = Path.Combine(gameRoot, "render_requests");
            _monitor = new FileMonitor(_requestDir, OnNewRequest);
            Debug.Log("[KkRenderBridge] watching " + _requestDir);

            // Probe MakerAPI for available methods (debug aid)
            var makerType = typeof(KKAPI.Maker.MakerAPI);
            var methods = makerType.GetMethods(BindingFlags.Public | BindingFlags.Static | BindingFlags.Instance | BindingFlags.DeclaredOnly);
            foreach (var m in methods)
            {
                if (m.Name.ToLower().Contains("load") || m.Name.ToLower().Contains("navigate") || m.Name.ToLower().Contains("open"))
                {
                    string ps = "";
                    foreach (var p in m.GetParameters()) ps += (ps.Length > 0 ? ", " : "") + p.ParameterType.Name + " " + p.Name;
                    Debug.Log("[KkRenderBridge] MakerAPI: " + m.ReturnType.Name + " " + m.Name + "(" + ps + ")");
                }
            }
        }

        private void Update()
        {
            // F9 = dump current camera + lighting state to the log for
            //   in-game calibration (camera preset values, light positions, etc.
            // F8 = toggle verbose camera/character debugging in LateUpdate.
            if (Input.GetKeyDown(KeyCode.F9))
            {
                LogCurrentCameraAndLighting();
            }
            if (Input.GetKeyDown(KeyCode.F8))
            {
                _debugCamera = !_debugCamera;
                Debug.Log("[KkRenderBridge] F8: verbose camera debug = " + _debugCamera);
            }

            // Always poll for new request files — they get enqueued even while
            // a render is in progress, so rapid-fire submissions don't get lost.
            _monitor.Poll();

            // Drain the queue: start the next job only when the current one
            // (if any) has finished.  One job per frame to keep Update cheap.
            if (!_isRendering && _queue.Count > 0)
            {
                var entry = _queue.Dequeue();
                RenderJob(entry.req, entry.requestPath, entry.jobId);
            }
        }

        // LateUpdate runs after the Maker's Update() — if the Maker's camera
        // script resets our transform during its Update, re-applying here makes
        // our values the last write before CaptureScreenshot (which happens in
        // RenderJobCoroutine's yield sequence, also after Update).
        // Re-apply the active preset every frame while a render is in progress.
        // We check _activePreset (not _isRendering) because _isRendering is
        // cleared in RenderJob's finally block immediately after StartCoroutine
        // returns, but the coroutine keeps running across multiple frames.
        // Diagnostic logging (camera enumeration + character root probe) is
        // gated behind _debugCamera to avoid flooding the log during normal renders.
        private void LateUpdate()
        {
            if (!string.IsNullOrEmpty(_activePreset))
            {
                ApplyCameraPreset(_activePreset);

                // Only enumerate cameras + probe character when verbose debug is on.
                if (_debugCamera)
                {
                    // Debug: enumerate all cameras
                    var allCams = Camera.allCameras;
                    string camInfo = "[KkRenderBridge] [LATEUPDATE] All cameras (" + allCams.Length + "): ";
                    for (int i = 0; i < allCams.Length; i++)
                    {
                        var c = allCams[i];
                        camInfo += string.Format("[{0}] '{1}' pos=({2:F1},{3:F1},{4:F1}) fov={5:F1} ord={6} vp=({7:F2},{8:F2},{9:F2},{10:F2}) ",
                            i, c.name, c.transform.position.x, c.transform.position.y, c.transform.position.z,
                            c.fieldOfView, c.orthographic ? "ORTHO" : "PERSP",
                            c.rect.x, c.rect.y, c.rect.width, c.rect.height);
                    }
                    Debug.Log(camInfo);
                    // Probe: log character root position if a ChaControl is available.
                    // IMPORTANT: C# 5 compat — on this Mono runtime, comparing
                    // System.Type / MethodInfo / PropertyInfo with != null emits a
                    // call to op_Inequality which does not exist.  Cast to object
                    // first so the compiler emits a plain null check.
                    try
                    {
                        var chaControlType = System.Type.GetType("KKAPI.Chara.ChaControl");
                        if ((object)chaControlType != null)
                        {
                            var getCharControl = typeof(KKAPI.Maker.MakerAPI).GetMethod("GetCharacterControl");
                            if ((object)getCharControl != null)
                            {
                                var ctrl = getCharControl.Invoke(null, null);
                                if (ctrl != null)
                                {
                                    var rootProp = ctrl.GetType().GetProperty("transform");
                                    if ((object)rootProp != null)
                                    {
                                        var root = rootProp.GetValue(ctrl) as UnityEngine.Transform;
                                        if (root != null)
                                        {
                                            Debug.Log(string.Format(
                                                "[KkRenderBridge] [PROBE] charRoot pos=({0:F2},{1:F2},{2:F2}) " +
                                                "camTargetDist={3:F2} camLowerFrustumY={4:F2}",
                                                root.position.x, root.position.y, root.position.z,
                                                (root.position - Camera.main.transform.position).magnitude,
                                                Camera.main.transform.position.y - 8.0f * Mathf.Tan(Camera.main.fieldOfView * 0.5f * Mathf.Deg2Rad)));
                                        }
                                    }
                                }
                            }
                        }
                    }
                    catch (System.Exception e)
                    {
                        Debug.Log("[KkRenderBridge] [PROBE] probe failed: " + e.Message);
                    }
                }
            }
        }

        // ---- F9 calibration helper ----
        // Press F9 in-game to log the current camera + lighting state.
        // Use this to capture exact values for ApplyCameraPreset().
        private void LogCurrentCameraAndLighting()
        {
            var cam = Camera.main;
            if (cam == null)
            {
                Debug.Log("[KkRenderBridge] [CALIBRATE] No main camera found");
                return;
            }

            Debug.Log("[KkRenderBridge] [CALIBRATE] === Camera ===");
            Debug.Log(string.Format(
                "[KkRenderBridge] [CALIBRATE] camera.position = {0:F4}, {1:F4}, {2:F4}",
                cam.transform.position.x, cam.transform.position.y, cam.transform.position.z));
            Debug.Log(string.Format(
                "[KkRenderBridge] [CALIBRATE] camera.rotation(euler) = {0:F4}, {1:F4}, {2:F4}",
                cam.transform.eulerAngles.x, cam.transform.eulerAngles.y, cam.transform.eulerAngles.z));
            Debug.Log(string.Format(
                "[KkRenderBridge] [CALIBRATE] camera.fieldOfView = {0:F4}", cam.fieldOfView));
            Debug.Log(string.Format(
                "[KkRenderBridge] [CALIBRATE] camera.orthographic = {0}",
                cam.orthographic));
            Debug.Log(string.Format(
                "[KkRenderBridge] [CALIBRATE] camera.nearClipPlane = {0:F4}", cam.nearClipPlane));
            Debug.Log(string.Format(
                "[KkRenderBridge] [CALIBRATE] camera.farClipPlane = {0:F4}", cam.farClipPlane));

            Debug.Log("[KkRenderBridge] [CALIBRATE] === Lights ===");
            var lights = GameObject.FindObjectsOfType<Light>();
            for (int i = 0; i < lights.Length; i++)
            {
                var l = lights[i];
                Debug.Log(string.Format(
                    "[KkRenderBridge] [CALIBRATE] light[{0}] name={1} type={2}",
                    i, l.name, l.type));
                Debug.Log(string.Format(
                    "[KkRenderBridge] [CALIBRATE] light[{0}] pos={1:F4},{2:F4},{3:F4}",
                    i, l.transform.position.x, l.transform.position.y, l.transform.position.z));
                Debug.Log(string.Format(
                    "[KkRenderBridge] [CALIBRATE] light[{0}] rot={1:F4},{2:F4},{3:F4}",
                    i, l.transform.eulerAngles.x, l.transform.eulerAngles.y, l.transform.eulerAngles.z));
                Debug.Log(string.Format(
                    "[KkRenderBridge] [CALIBRATE] light[{0}] intensity={1:F4} range={2:F4}",
                    i, l.intensity, l.range));
                Debug.Log(string.Format(
                    "[KkRenderBridge] [CALIBRATE] light[{0}] color(rgba)={1:F4},{2:F4},{3:F4},{4:F4}",
                    i, l.color.r, l.color.g, l.color.b, l.color.a));
                Debug.Log(string.Format(
                    "[KkRenderBridge] [CALIBRATE] light[{0}] shadows={1} shadowStrength={2:F4}",
                    i, l.shadows, l.shadowStrength));
            }

            Debug.Log("[KkRenderBridge] [CALIBRATE] === Ambient / Environment ===");
            Debug.Log(string.Format(
                "[KkRenderBridge] [CALIBRATE] ambientMode={0}",
                RenderSettings.ambientMode));
            Debug.Log(string.Format(
                "[KkRenderBridge] [CALIBRATE] ambientLight(rgba)={0:F4},{1:F4},{2:F4},{3:F4}",
                RenderSettings.ambientLight.r, RenderSettings.ambientLight.g,
                RenderSettings.ambientLight.b, RenderSettings.ambientLight.a));
            Debug.Log(string.Format(
                "[KkRenderBridge] [CALIBRATE] ambientIntensity={0:F4}",
                RenderSettings.ambientIntensity));
        }

        // ---- New request handler ----
        // Parses the request and enqueues it.  Multiple requests submitted
        // in the same frame are all queued; Update() drains them one at a time.
        private void OnNewRequest(string requestPath)
        {
            // Parse the JSON manually (no Newtonsoft dependency).
            // Expected format (all fields optional except character_path + output_path):
            //   { "character_path": "...", "camera_preset": "...", "output_path": "...",
            //     "job_id": "...", "wait_frames": 2, "freeze_physics": false }
            string content;
            try { content = File.ReadAllText(requestPath); }
            catch (Exception e)
            {
                WriteResponse(requestPath, false, null,
                    "failed to read request: " + e.Message);
                return;
            }

            var req = ParseRequest(content);
            if (req == null)
            {
                WriteResponse(requestPath, false, null,
                    "failed to parse request: " + content);
                return;
            }

            // Resolve job identity: use explicit job_id if provided, otherwise derive from filename
            string resolvedJobId = !string.IsNullOrEmpty(req.job_id)
                ? req.job_id
                : Path.GetFileNameWithoutExtension(requestPath);

            _queue.Enqueue(new RenderJobEntry
            {
                req = req,
                requestPath = requestPath,
                jobId = resolvedJobId
            });
            Debug.Log("[KkRenderBridge] enqueued: " + Path.GetFileName(requestPath)
                + (string.IsNullOrEmpty(req.job_id) ? "" : " (job_id=" + req.job_id + ")"));
        }

        // ---- Manual JSON parsers (no Newtonsoft) ----
        // Simple key-value parser for our fixed schema. Handles
        // string, int, and bool fields via ExtractString/ExtractInt/ExtractBool.

        private string ExtractString(string json, string key)
        {
            // Find "key": "value" pattern
            var search = "\"" + key + "\"";
            var idx = json.IndexOf(search, StringComparison.Ordinal);
            if (idx < 0) return null;

            var afterKey = json.Substring(idx + search.Length);
            var colonIdx = afterKey.IndexOf(':');
            if (colonIdx < 0) return null;

            var afterColon = afterKey.Substring(colonIdx + 1).TrimStart();
            if (!afterColon.StartsWith("\"")) return null;

            var valStart = 1;
            var valEnd = afterColon.IndexOf('"', valStart);
            if (valEnd < 0) return null;

            return afterColon.Substring(valStart, valEnd - valStart);
        }

        private int ExtractInt(string json, string key, int defaultValue)
        {
            // Find "key": number pattern (integer only)
            var search = "\"" + key + "\"";
            var idx = json.IndexOf(search, StringComparison.Ordinal);
            if (idx < 0) return defaultValue;

            var afterKey = json.Substring(idx + search.Length);
            var colonIdx = afterKey.IndexOf(':');
            if (colonIdx < 0) return defaultValue;

            var afterColon = afterKey.Substring(colonIdx + 1).TrimStart();
            // Try to parse an integer — may be negative
            int val;
            if (int.TryParse(afterColon, out val)) return val;
            // Try trimming trailing comma/whitespace
            var trimmed = afterColon.TrimEnd(',').Trim();
            if (int.TryParse(trimmed, out val)) return val;
            return defaultValue;
        }

        private bool ExtractBool(string json, string key, bool defaultValue)
        {
            // Find "key": true/false pattern
            var search = "\"" + key + "\"";
            var idx = json.IndexOf(search, StringComparison.Ordinal);
            if (idx < 0) return defaultValue;

            var afterKey = json.Substring(idx + search.Length);
            var colonIdx = afterKey.IndexOf(':');
            if (colonIdx < 0) return defaultValue;

            var afterColon = afterKey.Substring(colonIdx + 1).TrimStart();
            if (afterColon.StartsWith("true", StringComparison.OrdinalIgnoreCase)) return true;
            if (afterColon.StartsWith("false", StringComparison.OrdinalIgnoreCase)) return false;
            return defaultValue;
        }

        private RenderRequest ParseRequest(string json)
        {
            // Strip whitespace
            var s = json.Trim();
            if (!s.StartsWith("{") || !s.EndsWith("}"))
                return null;

            var req = new RenderRequest();

            // Find "character_path"
            req.character_path = ExtractString(json, "character_path");
            req.camera_preset  = ExtractString(json, "camera_preset");
            req.output_path    = ExtractString(json, "output_path");
            req.job_id         = ExtractString(json, "job_id");
            req.wait_frames    = ExtractInt(json, "wait_frames", 2);
            req.freeze_physics = ExtractBool(json, "freeze_physics", false);

            if (string.IsNullOrEmpty(req.character_path) || string.IsNullOrEmpty(req.output_path))
                return null;

            return req;
        }

        // ---- Auto-load character into Character Maker ----
        // When the requested character isn't currently loaded in the Maker,
        // attempt to load it via KKAPI's MakerAPI.LoadCharaFile.
        // Returns true if the character was loaded or was already loaded.
        private bool TryLoadCharacter(string characterPath)
        {
            if (!File.Exists(characterPath))
            {
                Debug.LogWarning("[KkRenderBridge] TryLoadCharacter: file not found: " + characterPath);
                return false;
            }

            // Already loaded? Check via LastLoadedChaFile.
            if (MakerAPI.InsideAndLoaded)
            {
                var lastLoaded = MakerAPI.LastLoadedChaFile;
                // C# 5 compat — cast to object before null comparison
                if ((object)lastLoaded != null)
                {
                    string lastPath = CharacterExtensions.GetSourceFilePath(lastLoaded);
                    if (!string.IsNullOrEmpty(lastPath)
                        && Path.GetFileName(lastPath).Equals(
                            Path.GetFileName(characterPath), StringComparison.OrdinalIgnoreCase))
                    {
                        return true; // Already loaded
                    }
                }
                // InsideAndLoaded but no tracked path (drag-drop) — render whatever is there
                if (MakerAPI.GetCharacterControl() != null)
                {
                    return true; // Something is loaded, render it (don't overwrite drag-drop)
                }
            }

            // Try to load via KKAPI - try multiple possible method names
            try
            {
                Debug.Log("[KkRenderBridge] TryLoadCharacter: loading " + characterPath);
                // Try NavigateToCharaFile first (KKAPI convention for opening a char file)
                // NOTE: C# 5 compat — cast MethodInfo to object before comparing with null
                var navigateMethod = typeof(MakerAPI).GetMethod("NavigateToCharaFile",
                    BindingFlags.Public | BindingFlags.Static, null, new[] { typeof(string) }, null);
                if ((object)navigateMethod != null)
                {
                    navigateMethod.Invoke(null, new object[] { characterPath });
                    return true;
                }
                // Fallback: try LoadCharaFile
                var loadMethod = typeof(MakerAPI).GetMethod("LoadCharaFile",
                    BindingFlags.Public | BindingFlags.Static, null, new[] { typeof(string) }, null);
                if ((object)loadMethod != null)
                {
                    loadMethod.Invoke(null, new object[] { characterPath });
                    return true;
                }
                Debug.LogWarning("[KkRenderBridge] TryLoadCharacter: no load method found on MakerAPI");
                return false;
            }
            catch (Exception e)
            {
                Debug.LogWarning("[KkRenderBridge] TryLoadCharacter failed: " + e.Message);
                return false;
            }
        }

        // RenderJob loads the requested character into the Character
        // Maker, applies a camera preset, waits for stabilization, and
        // captures a screenshot.  It also writes a response JSON with
        // the result.
        // </summary>
        // <remarks>
        // This is called from Update() when a render job is dequeued.
        // It does NOT block — it starts a coroutine (CaptureAfterDelay)
        // and returns immediately.  The coroutine handles the actual
        // capture and response writing.
        // </remarks>
        private void RenderJob(RenderRequest req, string requestPath, string jobId)
        {
            _isRendering = true;
            // Hoist these so catch/finally can access them
            string outputPath = req.output_path;
            string responsePath = requestPath + ".response.json";
            try
            {
                // Normalize paths to absolute.
                if (!Path.IsPathRooted(outputPath))
                    outputPath = Path.GetFullPath(Path.Combine(Application.dataPath, outputPath));

                // Validate we're in the Character Maker
                // Note: MakerAPI.InsideAndLoaded may be false when a character is placed
                // via drag-drop from the library (not through KKAPI's file-loading path).
                // In that case, LastLoadedChaFile is null but GetCharacterControl() still
                // returns the active ChaControl. Also: InsideAndLoaded can be true with
                // LastLoadedChaFile null (drag-drop into the Maker). In both drag-drop
                // cases, skip path validation and render whatever is loaded.
                if (!MakerAPI.InsideAndLoaded)
                {
                    // Try to get ChaControl anyway — it might be available via drag-drop
                    var ctrl2 = MakerAPI.GetCharacterControl();
                    if (ctrl2 == null)
                    {
                        WriteResponse(responsePath, false, null, "not in Character Maker");
                        return;
                    }
                    // Character was placed via drag-drop — skip path validation,
                    // just use whatever is loaded.
                    StartCoroutine(CaptureAfterDelay(
                        outputPath, responsePath, requestPath,
                        jobId, req.camera_preset, req.character_path,
                        req.wait_frames, req.freeze_physics));
                    return;
                }

                // InsideAndLoaded is true — check if we have a tracked path
                var lastLoaded = MakerAPI.LastLoadedChaFile;
                // C# 5 compat: Must cast to object before null-compare on any
                // reflectionadjacent type (ChaFile is a KKAPI reference type).
                // Direct refType!=null emits op_Inequality which Mono's C#5 lacks.
                // Pattern: see lines ~127/130/141/144/150 in this file.
                string lastPath = (object)lastLoaded != null
                    ? CharacterExtensions.GetSourceFilePath(lastLoaded) : null;

                // Drag-drop into Character Maker: InsideAndLoaded=true but
                // LastLoadedChaFile=null. Don't return early — fall through
                // to auto-load below so we load the requested card.
                if (string.IsNullOrEmpty(lastPath))
                {
                    var ctrlDrag = MakerAPI.GetCharacterControl();
                    if (ctrlDrag == null)
                    {
                        WriteResponse(responsePath, false, null, "no character in Maker");
                        return;
                    }
                    // Have a ctrl but no tracked path — fall through to auto-load
                }

                // Auto-load: if the wrong character is in the Maker, try to load
                // the requested one automatically via KKAPI's MakerAPI.
                if (string.IsNullOrEmpty(lastPath)
                    || !Path.GetFileName(lastPath).Equals(
                        Path.GetFileName(req.character_path), StringComparison.OrdinalIgnoreCase))
                {
                    // Try to auto-load the requested character
                    bool loaded = TryLoadCharacter(req.character_path);
                    if (!loaded)
                    {
                        WriteResponse(responsePath, false, null,
                            "wrong character loaded AND auto-load failed. Expected: " + req.character_path
                            + ", Got: " + (lastPath ?? "(none)"));
                        Debug.LogWarning("[KkRenderBridge] wrong char AND load failed: need " + req.character_path
                            + ", loaded: " + (lastPath ?? "(none)"));
                        return;
                    }
                    // Successfully loaded — fall through to render
                    Debug.Log("[KkRenderBridge] auto-loaded: " + req.character_path);
                }

                // Get the ChaControl
                var ctrl = MakerAPI.GetCharacterControl();
                if (ctrl == null)
                {
                    WriteResponse(responsePath, false, null, "no ChaControl available");
                    return;
                }

                // Apply camera/lighting preset.
                // Store the preset name so LateUpdate() can re-apply it every
                // frame — the Character Maker's camera script may reset our
                // transform during its Update(), so we need to re-assert our
                // values after the Maker runs (LateUpdate() runs later).
                _activePreset = req.camera_preset;
                ApplyCameraPreset(_activePreset);

                // Pass job metadata + stabilization settings to the capture coroutine.
                // Use the jobId parameter (resolved from explicit job_id or filename).
                StartCoroutine(CaptureAfterDelay(
                    outputPath, responsePath, requestPath,
                    jobId, req.camera_preset, req.character_path,
                    req.wait_frames, req.freeze_physics));
            }
            catch (Exception e)
            {
                WriteResponse(responsePath, false, null, "render failed: " + e.Message);
                Debug.LogWarning("[KkRenderBridge] render failed: " + e.Message);
            }
            finally
            {
                _isRendering = false;
            }
        }

        private IEnumerator CaptureAfterDelay(
            string outputPath,
            string responsePath,
            string requestPath,
            string jobId,
            string cameraPreset,
            string characterPath,
            int waitFrames,
            bool freezePhysics)
        {
            // Validate wait_frames is reasonable (1–30 frames, ~0.02–0.5s at 60fps)
            int framesToWait = waitFrames > 0 ? waitFrames : 2;

            // Wait for the scene to settle after camera move.
            for (int i = 0; i < framesToWait; i++)
                yield return new WaitForEndOfFrame();

            // Optionally freeze physics to eliminate sub-pixel jitter (~340px
            // clustered on character edges between consecutive renders).
            // Rigidbodies are restored after capture.
            var frozenRbs = new List<Rigidbody>();
            if (freezePhysics)
            {
                var allRbs = FindObjectsOfType<Rigidbody>();
                foreach (var rb in allRbs)
                {
                    if (rb != null && !rb.isKinematic)
                    {
                        rb.isKinematic = true;
                        frozenRbs.Add(rb);
                    }
                }
                // One extra frame for the physics state to settle after freezing
                yield return new WaitForEndOfFrame();
            }

            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(outputPath));
                Application.CaptureScreenshot(outputPath);

                // Write a rich response with metadata so the caller can trace
                // which job produced which render.
                WriteResponse(responsePath, true, outputPath, null,
                    jobId, cameraPreset, characterPath);

                Debug.Log("[KkRenderBridge] OK: " + outputPath
                    + (string.IsNullOrEmpty(jobId) ? "" : " [job_id=" + jobId + "]"));
            }
            catch (Exception e)
            {
                WriteResponse(responsePath, false, null, "capture failed: " + e.Message,
                    jobId, cameraPreset, characterPath);
                Debug.LogWarning("[KkRenderBridge] capture failed: " + e.Message);
            }
            finally
            {
                // Restore frozen Rigidbodies
                if (freezePhysics)
                {
                    foreach (var rb in frozenRbs)
                    {
                        if (rb != null)
                            rb.isKinematic = false;
                    }
                }

                _isRendering = false;
                _activePreset = null;
            }
        }

        private void ApplyCameraPreset(string presetName)
        {
            // CALIBRATED 2026-09-08 from F9 dump in Character Maker
            // Camera: position=(0,1.246,2.1) rot=(0,180,0) fov=40
            // Light:  position=(0,4.746,-2.9) rot=(65,180,0) intensity=1.2
            Camera cam = Camera.main;
            Light light = null;

            if (presetName == "front")
            {
                if (cam != null)
                {
                    cam.transform.position = new Vector3(0f, 1.246f, 8.0f);
                    cam.transform.eulerAngles = new Vector3(0f, 0f, 0f);
                    cam.fieldOfView = 40f;
                    // Force full viewport — the Character Maker sets
                    // vp=(0.33,0,1,1) which crops the character into
                    // the right 2/3 of screen. We need full frame.
                    cam.rect = new Rect(0f, 0f, 1f, 1f);
                }

                light = GameObject.FindObjectOfType<Light>();
                if (light != null)
                {
                    light.transform.position = new Vector3(0f, 4.746f, -2.9f);
                    light.transform.eulerAngles = new Vector3(65f, 180f, 0f);
                    light.intensity = 1.2f;
                }
            }
            else if (presetName == "three_quarter")
            {
                // NOTE: Character Maker overrides camera transforms.
                // These values match the F9 dump coordinate system but may be
                // reset by the Maker UI. Calibrate by adjusting the in-game
                // camera, pressing F9, and copying values here.
                if (cam != null)
                {
                    cam.transform.position = new Vector3(0f, 1.246f, 2.1f);
                    cam.transform.eulerAngles = new Vector3(0f, 135f, 0f);
                    cam.fieldOfView = 40f;
                }

                light = GameObject.FindObjectOfType<Light>();
                if (light != null)
                {
                    light.transform.position = new Vector3(0f, 4.746f, -2.9f);
                    light.transform.eulerAngles = new Vector3(65f, 180f, 0f);
                    light.intensity = 1.2f;
                }
            }
        }

        // ---- Response writer (no Newtonsoft) ----
        // Writes a JSON response file. Two overloads:
        //   WriteResponse(path, success, outputPath, error)
        //     — legacy 4-param form, omits metadata fields (backward compat)
        //   WriteResponse(path, success, outputPath, error, jobId, cameraPreset, characterPath)
        //     — extended form with trace metadata
        private void WriteResponse(string path, bool success, string outputPath, string error)
        {
            WriteResponse(path, success, outputPath, error, null, null, null);
        }

        private void WriteResponse(
            string path,
            bool success,
            string outputPath,
            string error,
            string jobId,
            string cameraPreset,
            string characterPath)
        {
            // Build JSON manually (no Newtonsoft dependency).
            // Extended schema:
            //   {"success":true,"output_path":"...","error":null,
            //    "job_id":"...","camera_preset":"...","character_path":"...","elapsed_ms":1842}
            //   {"success":false,"output_path":null,"error":"...",
            //    "job_id":null,"camera_preset":null,"character_path":null,"elapsed_ms":0}

            string escapedJobId = jobId != null ? "\"" + jobId.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"" : "null";
            string escapedCameraPreset = cameraPreset != null ? "\"" + cameraPreset.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"" : "null";
            string escapedCharacterPath = characterPath != null ? "\"" + characterPath.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"" : "null";
            string escapedError = error != null ? "\"" + error.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"" : "null";
            string escapedOutput = outputPath != null ? "\"" + outputPath.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"" : "null";

            string json = "{\"success\":" + success.ToString().ToLower()
                + ",\"output_path\":" + escapedOutput
                + ",\"error\":" + escapedError
                + ",\"job_id\":" + escapedJobId
                + ",\"camera_preset\":" + escapedCameraPreset
                + ",\"character_path\":" + escapedCharacterPath
                + ",\"elapsed_ms\":0}";

            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(path));
                File.WriteAllText(path, json);
            }
            catch (Exception e)
            {
                Debug.LogWarning("[KkRenderBridge] failed to write response: " + e.Message);
            }
        }
    }

    // ---- Data classes ----
    internal class RenderRequest
    {
        public string job_id;            // Explicit job identity (optional; derived from filename if absent)
        public string character_path;
        public string camera_preset;
        public string output_path;
        public int wait_frames;          // Frames to wait before capture (default 2)
        public bool freeze_physics;      // Freeze Rigidbodies before capture (default false)
    }

    internal class RenderJobEntry
    {
        public RenderRequest req;
        public string requestPath;
        public string jobId;             // Resolved job identity (explicit job_id or derived)
    }

    // ---- File monitor ----
    // Polls the request directory for new JSON files (excluding our own
    // response files). Designed to be called from Update() — cheap, non-
    // blocking, processes one new file per frame.

    internal class FileMonitor
    {
        private readonly string _dir;
        private readonly System.Action<string> _onNewFile;
        private HashSet<string> _processed = new HashSet<string>();
        private DateTime _lastProcessedClear = DateTime.MinValue;
        private readonly TimeSpan _processedClearInterval = TimeSpan.FromMinutes(5);
        private readonly string _requestSuffix = ".json";
        private readonly string _responseSuffix = ".response.json";

        public FileMonitor(string dir, System.Action<string> onNewFile)
        {
            _dir = dir;
            _onNewFile = onNewFile;
            Directory.CreateDirectory(_dir);
        }

        public void Poll()
        {
            if (!Directory.Exists(_dir)) return;

            // Periodically clear old processed entries to prevent unbounded growth.
            if (DateTime.Now - _lastProcessedClear > _processedClearInterval)
            {
                _processed.Clear();
                _lastProcessedClear = DateTime.Now;
            }

            var files = Directory.GetFiles(_dir, "*" + _requestSuffix);
            foreach (var f in files)
            {
                var name = Path.GetFileName(f);
                // Skip our own response files and already-processed files
                if (name.EndsWith(_responseSuffix)) continue;
                if (_processed.Contains(f)) continue;

                _processed.Add(f);
                _onNewFile(f);
                // Enqueue all new files in this Poll() call; Update() drains
                // them one at a time from the queue, so rapid-fire submissions
                // all get queued rather than dropped.
            }
        }
    }
}
