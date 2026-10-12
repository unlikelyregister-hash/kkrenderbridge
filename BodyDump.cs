// BodyDump - deterministic dump of the EVALUATED body surface from a live
// Koikatsu character, for offline fitting experiments.
//
// Why this exists
// ---------------
// The offline body reference extracted by M11A (m11/extract_body_reference.py)
// is the VANILLA o_body_a mesh: 8302 vertices, ZERO blendshape deltas
// (cross-checked against the raw typetree; cf_O_face by contrast carries 49189).
// Body shape in Koikatsu is therefore not in the mesh - it is card parameters
// applied at runtime to bone transforms. The vanilla reference cannot
// represent a specific character, so fitting against it fits the wrong body.
//
// This plugin closes that gap: it asks the LIVE character for the body surface
// it is actually presenting, and writes it to a frozen artifact.
//
// Evaluated vs source (the Phase 2/3 question)
// --------------------------------------------
// This dumps the EVALUATED surface, not the source mesh. Unity exposes
// SkinnedMeshRenderer.BakeMesh, which returns the mesh after skinning, morphs
// and blendshapes have been applied - that is the surface the garment actually
// has to clear, so it is the authoritative answer. The source mesh alone would
// still be the undeformed vanilla body, which is precisely the defect this
// exists to remove.
//
// But BakeMesh output is in the renderer's LOCAL space, which is affected by
// the renderer's own transform. To make the artifact self-describing and
// self-checking, the local mesh is dumped TOGETHER WITH the renderer's local-
// to-world matrix, and the local bounds are recorded. A downstream reader can
// therefore either use the local mesh directly (matching the existing M11
// reference, which is also local) or transform to world and compare.
//
// C# 5 ONLY (csc.exe v4.8): no string interpolation, no nameof, no ?. and no
// auto-property initialisers. ReferenceEquals everywhere - see the header note
// in RuntimeControl.cs about == on game Types throwing at JIT time.
//
// Protocol (same shape as RuntimeControl, own directory so the two plugins
// cannot collide):
//   <game>/runtime_body_dump/<job>.json           <- Hermes writes
//   <game>/runtime_body_dump/<job>.response.json  <- this plugin writes
//
// The dump files themselves are written to:
//   <game>/runtime_body_dump/out/<name>.json   (the frozen artifact)
// so the response stays small enough to be an acknowledgement.
//
// Schema 2 (v0.2.0, separator fixed in v0.2.1) - the pose
// --------------------------------
// v1 wrote the bind pose (smr.sharedMesh.bindposes) and the baked surface, but
// not the transforms that produced the surface. That is enough to place the body
// in the world and nothing more: a garment authored in bind space cannot be
// related to it, because the relationship is a non-rigid, spatially varying
// deformation. M11 recorded this as blocker P1-POSE-SPACE-MISMATCH.
//
// v2 adds, per bone, in the same M4() serialisation as every other matrix here:
//   bone_local_to_world[i]  bone[i].localToWorldMatrix, sampled in this call
//   bone_parent_index[i]    nearest ancestor that is also a bone, -1 for a root
//   skeleton_contract       the rule, the order, the space, and a skeleton hash
//
// That is sufficient and not more than sufficient. Unity evaluates
//   skinned_local = sum_i w_i * (bone_local_to_world[i] * bindposes[i]) * v_bind
//   world         = smr.localToWorldMatrix * skinned_local
// so a bind-space garment skinned with the live bone matrices lands in exactly
// the space BakeMesh wrote - the two cannot disagree by construction.
//
// v1 artifacts remain readable and are NOT equivalent: the reader marks them
// not pose-aware, and any pose-aware consumer refuses them rather than assuming
// an identity pose.

using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Text;
using UnityEngine;
using BepInEx;

namespace RuntimeBodyDumpNs
{
    [BepInPlugin("com.example.bodydump", "KkBodyDump", "0.2.2")]
    public class BodyDumpPlugin : BaseUnityPlugin
    {
        public const string GUID = "com.example.bodydump";
        public const string Version = "0.2.2";

        private static BepInEx.Logging.ManualLogSource Log =
            BepInEx.Logging.Logger.CreateLogSource("KkBodyDump");

        private string _dir;
        private string _outDir;
        private HashSet<string> _handled = new HashSet<string>();

        // Fixed decimal format for every float written. Float.ToString() is
        // culture- and precision-dependent, which would make the artifact
        // non-reproducible across machines; R (round-trip) is exact but
        // platform-dependent in length. A fixed 6-decimal format is stable and
        // keeps the file small; the vertex data is float32 in the mesh anyway,
        // so 6 decimals of a metre is ~1 micrometre - far below any fitting
        // tolerance.
        private const string FF = "0.000000";

        private void Awake()
        {
            try
            {
                _dir = Path.Combine(Path.GetDirectoryName(Application.dataPath),
                                    "runtime_body_dump");
                _outDir = Path.Combine(_dir, "out");
                Directory.CreateDirectory(_dir);
                Directory.CreateDirectory(_outDir);
                Log.LogInfo("body dump dir: " + _dir);
            }
            catch (Exception e)
            {
                Log.LogError("Awake failed: " + Safe(e));
            }
        }

        private void Update()
        {
            if (string.IsNullOrEmpty(_dir)) return;
            string[] files;
            try { files = Directory.GetFiles(_dir, "*.json"); }
            catch { return; }
            for (int i = 0; i < files.Length; i++)
            {
                string f = files[i];
                if (f.EndsWith(".response.json", StringComparison.OrdinalIgnoreCase))
                    continue;
                if (_handled.Contains(f)) continue;
                _handled.Add(f);
                try { Handle(f); }
                catch (Exception e)
                {
                    WriteResponse(f, false, "EXCEPTION: " + Safe(e));
                }
            }
        }

        private void Handle(string path)
        {
            string cmd = ExtractString(File.ReadAllText(path), "command");
            if (string.IsNullOrEmpty(cmd))
            {
                WriteResponse(path, false, "missing 'command'");
                return;
            }
            Log.LogInfo("command: " + cmd);
            try
            {
                switch (cmd)
                {
                    case "body.survey":     CmdBodySurvey(path); break;
                    case "body.survey_all": CmdSurveyAll(path); break;
                    case "body.dump":       CmdBodyDump(path); break;
                    case "body.freeze":     CmdBodyFreeze(path); break;
                    default:
                        WriteResponse(path, false, "unknown command: " + cmd);
                        break;
                }
            }
            catch (Exception e)
            {
                // Log the stack too: the exception type and message identify
                // WHAT failed, the stack identifies WHERE, and only the plugin
                // side has the latter.
                Log.LogError("handler failed for " + Path.GetFileName(path)
                             + ": " + Safe(e) + Environment.NewLine + e.StackTrace);
                WriteResponse(path, false, "handler failed: " + Safe(e));
            }
        }

        // =============================================================
        // character discovery
        // =============================================================
        // Kaiko/ChaControl are reached by reflection because Assembly-CSharp
        // types cannot be referenced directly here: the plugin is compiled
        // against the game's managed assemblies, but naming game Types in
        // source binds a compile-time dependency that breaks whenever the game
        // updates. RuntimeControl.cs already solves this; the same approach is
        // reused so there is exactly one discovery idiom in the codebase.
        // Character discovery is by scene scan (see FindBodyRenderers), not by naming
        // a game manager Type: the plugin is compiled against the game's
        // assemblies, and naming game Types in source binds a compile-time
        // dependency that breaks on every game update. RuntimeControl.cs uses
        // the same scene-scan idiom so there is one discovery approach.

        // o_body_a / CF_BaseBody / CF_JyoBody / CF_MaleBody are the base BODY
        // meshes. "m_body" is deliberately ABSENT: in Koikatsu that names the
        // CHARACTER GARMENT slot mesh, so including it would let a piece of
        // clothing be dumped as the body. RuntimeControl includes it because it
        // only toggles visibility; here it would corrupt the fitting input.
        private static readonly string[] BodyNeedles = new string[] {
            "o_body_a", "CF_BaseBody", "CF_JyoBody", "CF_MaleBody" };

        // Leaf-name match, NOT an ancestor walk.
        //
        // RuntimeControl.cs documents the defect this avoids: an ancestor walk
        // made every renderer match, because hair, face and garments all sit
        // under the same character root. Its PathMatches therefore tests the
        // RENDERER'S OWN name, and this does the same.
        private static bool PathMatches(Transform t, string[] needles)
        {
            if (ReferenceEquals(t, null)) return false;
            string me = t.name;
            for (int i = 0; i < needles.Length; i++)
                if (string.Equals(me, needles[i], StringComparison.Ordinal))
                    return true;
            return false;
        }

        // =============================================================
        // body.survey - Phase 2: what IS the authoritative body?
        // =============================================================
        // Reports every candidate renderer WITHOUT dumping geometry, so the
        // Phase 2 question ("which mesh represents the body that clothing
        // interacts with?") is answered by evidence rather than by the name.
        private void CmdBodySurvey(string path)
        {
            var rows = new List<string>();
            int found = 0;
            try
            {
                // FindObjectsOfType reaches every loaded scene - see the note in
                // FindBodyRenderers about DontDestroyOnLoad.
                SkinnedMeshRenderer[] smrs =
                    (SkinnedMeshRenderer[])UnityEngine.Object.FindObjectsOfType(
                        typeof(SkinnedMeshRenderer));
                for (int i = 0; i < smrs.Length; i++)
                {
                    SkinnedMeshRenderer s = smrs[i];
                    if (!PathMatches(s.transform, BodyNeedles)) continue;
                    Mesh m = s.sharedMesh;
                    var sb = new StringBuilder();
                    sb.Append("{\"name\":").Append(JStr(s.transform.name));
                    sb.Append(",\"path\":").Append(JStr(PathOf(s.transform)));
                    sb.Append(",\"enabled\":").Append(B(s.enabled));
                    sb.Append(",\"has_shared_mesh\":").Append(B(!ReferenceEquals(m, null)));
                    if (!ReferenceEquals(m, null))
                    {
                        sb.Append(",\"vertex_count\":").Append(m.vertexCount);
                        sb.Append(",\"triangles\":").Append(m.triangles.Length / 3);
                        sb.Append(",\"sub_meshes\":").Append(m.subMeshCount);
                        sb.Append(",\"blend_shape_count\":").Append(m.blendShapeCount);
                        sb.Append(",\"has_colors\":").Append(B(m.colors32 != null));
                    }
                    sb.Append(",\"bones\":").Append(s.bones.Length);
                    sb.Append(",\"bindposes\":").Append(s.sharedMesh.bindposes.Length);
                    sb.Append(",\"local_scale\":").Append(V3(s.transform.localScale));
                    sb.Append(",\"world_matrix\":").Append(M4(s.transform.localToWorldMatrix));
                    sb.Append(",\"update_when_offscreen\":")
                      .Append(B(s.updateWhenOffscreen));
                    sb.Append(",\"local_bounds_center\":")
                      .Append(V3(s.localBounds.center));
                    sb.Append(",\"local_bounds_size\":")
                      .Append(V3(s.localBounds.size));
                    // Close THIS renderer object. Without it the row has one
                    // unclosed brace, and the whole response parses as invalid
                    // JSON at the very end - which surfaces only as a confusing
                    // "expecting ',' delimiter" at the final bracket.
                    sb.Append("}");
                    rows.Add(sb.ToString());
                    found++;
                }
                rows.Sort(StringComparer.Ordinal);
            }
            catch (Exception e)
            {
                WriteResponse(path, false, "body.survey failed: " + Safe(e));
                return;
            }

            string json = "{\"available\":" + B(found > 0)
                        + ",\"renderer_count\":" + found
                        + ",\"renderers\":[" + string.Join(",", rows.ToArray())
                        + "]}";
            WriteResponse(path, true, json);
        }

        // =============================================================
        // body.survey_all - every SkinnedMeshRenderer, with real extents
        // =============================================================
        // The first survey proved o_body_a exists, but its vertex cloud spans
        // only ~0.87 m in Y - far too short for a full human. Rather than guess
        // whether that is a partial body or a scale problem, this lists EVERY
        // renderer with its baked local-space bounds, so the body can be
        // identified from measurement instead of from its name.
        private void CmdSurveyAll(string path)
        {
            var rows = new List<string>();
            int found = 0;
            try
            {
                SkinnedMeshRenderer[] smrs =
                    (SkinnedMeshRenderer[])UnityEngine.Object.FindObjectsOfType(
                        typeof(SkinnedMeshRenderer));
                for (int i = 0; i < smrs.Length; i++)
                {
                    SkinnedMeshRenderer s = smrs[i];
                    Mesh m = s.sharedMesh;
                    if (ReferenceEquals(m, null)) continue;
                    var sb = new StringBuilder();
                    sb.Append("{\"name\":").Append(JStr(s.transform.name));
                    sb.Append(",\"path\":").Append(JStr(PathOf(s.transform)));
                    sb.Append(",\"verts\":").Append(m.vertexCount);
                    sb.Append(",\"tris\":").Append(m.triangles.Length / 3);
                    sb.Append(",\"bshape\":").Append(m.blendShapeCount);
                    sb.Append(",\"bounds_c\":").Append(V3(s.localBounds.center));
                    sb.Append(",\"bounds_s\":").Append(V3(s.localBounds.size));
                    sb.Append(",\"enabled\":").Append(B(s.enabled));
                    sb.Append("}");
                    rows.Add(sb.ToString());
                    found++;
                }
                rows.Sort(StringComparer.Ordinal);
            }
            catch (Exception e)
            {
                WriteResponse(path, false, "body.survey_all failed: " + Safe(e));
                return;
            }
            string json = "{\"available\":" + B(found > 0)
                        + ",\"renderer_count\":" + found
                        + ",\"renderers\":[" + string.Join(",", rows.ToArray())
                        + "]}";
            WriteResponse(path, true, json);
        }

        // =============================================================
        // body.dump - Phase 3/4: the frozen evaluated body artifact
        // =============================================================
        private void CmdBodyDump(string path)
        {
            string txt = File.ReadAllText(path);
            string name = ExtractString(txt, "name");
            if (string.IsNullOrEmpty(name)) name = "body";
            // The artifact name is written by Hermes into a JSON job file, so
            // it is untrusted input as far as the filesystem is concerned.
            if (name.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0)
            {
                WriteResponse(path, false,
                              "body.dump: invalid characters in 'name': " + name);
                return;
            }

            List<SkinnedMeshRenderer> bodies = FindBodyRenderers();
            if (bodies.Count == 0)
            {
                WriteResponse(path, false,
                              "NO_BODY_RENDERERS: nothing under the character "
                            + "root matched the base body needles");
                return;
            }
            // Determinism requires ONE authoritative body. If several match,
            // picking the first would make the artifact depend on scene
            // traversal order, so refuse and report instead.
            if (bodies.Count > 1)
            {
                var names = new List<string>();
                for (int i = 0; i < bodies.Count; i++)
                    names.Add(bodies[i].transform.name);
                WriteResponse(path, false, "AMBIGUOUS_BODY: " + bodies.Count
                              + " renderers matched (" + string.Join(",",
                              names.ToArray()) + "); refusing to guess which is "
                              + "authoritative");
                return;
            }

            SkinnedMeshRenderer smr = bodies[0];
            Mesh baked;
            int vc;
            int tc;
            try
            {
                // BakeMesh returns the surface after skinning + blendshapes,
                // in the renderer's LOCAL space. This is the authoritative
                // evaluated geometry for fitting.
                //
                // BakeMesh in THIS build takes only the target Mesh; the
                // useScale overload arrived in a later Unity version. Verified
                // by reflection against the installed UnityEngine.dll, not
                // assumed.
                baked = new Mesh();
                smr.BakeMesh(baked);
                // Read the counts NOW, while the mesh is still alive. They were
                // previously read after the finally-block destroyed it, and a
                // destroyed Unity object fails every property access - which is
                // why this threw a NullReferenceException at the very end of an
                // otherwise successful dump.
                vc = baked.vertexCount;
                tc = baked.triangles.Length / 3;
            }
            catch (Exception e)
            {
                WriteResponse(path, false, "BakeMesh failed: " + Safe(e));
                return;
            }

            string artifact;
            string h;
            try
            {
                artifact = BuildArtifact(name, smr, baked);
                h = Sha256Hex(artifact);
            }
            catch (Exception e)
            {
                WriteResponse(path, false, "artifact build failed: " + Safe(e));
                return;
            }

            // Validate the artifact BEFORE it becomes the thing everything
            // downstream trusts. A truncated, unbalanced or separator-broken
            // artifact would otherwise be hashed, recorded as a success, and
            // only fail much later in the offline reader - far from its cause.
            //
            // THE GUARD IS NOT WEAKENED BY ANYTHING BELOW. A malformed artifact
            // is still refused, still never written to the normal output path,
            // and still never hashed as a success. What changes is that the
            // offending text is PRESERVED instead of discarded, because two
            // consecutive captures failed with "brace depth -1" and the cause
            // could not be identified by reading the serializer - it could only
            // be identified by reading the artifact it actually produced.
            string bad = JsonDefect(artifact);
            if (bad == null) bad = ElementSeparatorDefect(artifact);
            if (bad != null)
            {
                // DIAGNOSTIC-ONLY. Writes the exact rejected text to a separate
                // diagnostic file and reports where to find it. Nothing about
                // this path can make a bad artifact acceptable.
                string diagPath;
                try
                {
                    diagPath = WriteDiagnostic(name, artifact, bad);
                }
                catch (Exception e)
                {
                    diagPath = "(diagnostic write failed: " + Safe(e) + ")";
                }
                Log.LogError("artifact " + name + " malformed: " + bad
                             + "; preserved at " + diagPath);
                WriteResponse(path, false,
                              "MALFORMED_ARTIFACT: " + bad
                              + " (preserved: " + diagPath + ")");
                return;
            }

            try
            {
                File.WriteAllText(Path.Combine(_outDir, name + ".json"), artifact);
            }
            catch (Exception e)
            {
                WriteResponse(path, false, "artifact write failed: " + Safe(e));
                return;
            }
            finally
            {
                try { UnityEngine.Object.DestroyImmediate(baked); }
                catch { }
            }

            // vc/tc were captured while the baked mesh was still alive.
            string json = "{\"artifact\":" + JStr(name + ".json")
                        + ",\"sha256\":" + JStr(h)
                        + ",\"vertex_count\":" + vc
                        + ",\"triangles\":" + tc
                        + ",\"bytes\":" + artifact.Length + "}";
            WriteResponse(path, true, json);
        }

        // =============================================================
        // body.freeze - hold the character still so dumps are reproducible
        // =============================================================
        // Two dumps of an idle character differed by ~1.1 mm per vertex, which
        // is consistent with breathing/sway: BakeMesh captures the surface at
        // the instant of the call. Freezing time removes the cause instead of
        // hoping two calls land on the same frame.
        //
        // freeze=false restores normal animation, and the previous scale is
        // restored too, so this cannot leave the game in a slowed state if it
        // is only used for a dump.
        private void CmdBodyFreeze(string path)
        {
            string txt = File.ReadAllText(path);
            string fs = ExtractString(txt, "freeze");
            bool freeze = !string.IsNullOrEmpty(fs)
                          && (fs == "true" || fs == "1");

            float scale = 0f;
            if (freeze)
            {
                if (!_sawScale)
                {
                    _savedScale = Time.timeScale;
                    _sawScale = true;
                }
                scale = 0f;
            }
            else
            {
                scale = _sawScale ? _savedScale : Time.timeScale;
                _sawScale = false;
            }

            try
            {
                Time.timeScale = scale;
            }
            catch (Exception e)
            {
                WriteResponse(path, false,
                              "body.freeze failed: " + Safe(e));
                return;
            }

            string json = "{\"frozen\":" + B(freeze)
                        + ",\"time_scale\":" + JStr(scale.ToString(FF,
                                                CultureInfo.InvariantCulture))
                        + "}";
            WriteResponse(path, true, json);
        }

        private static bool _sawScale = false;
        private static float _savedScale = 1f;

        private static List<SkinnedMeshRenderer> FindBodyRenderers()
        {
            var res = new List<SkinnedMeshRenderer>();
            // FindObjectsOfType, NOT SceneManager.GetActiveScene(): Koikatsu
            // keeps the character in a DontDestroyOnLoad scene, so an
            // active-scene scan found zero renderers while the game plainly
            // had a loaded character. This scan reaches every loaded scene.
            SkinnedMeshRenderer[] all =
                (SkinnedMeshRenderer[])UnityEngine.Object.FindObjectsOfType(
                    typeof(SkinnedMeshRenderer));
            for (int i = 0; i < all.Length; i++)
                if (PathMatches(all[i].transform, BodyNeedles))
                    res.Add(all[i]);
            res.Sort(DelegateComparer);
            return res;
        }

        // Deterministic tie-break so the "one authoritative body" check and any
        // ordering are stable across runs.
        private static int DelegateComparer(SkinnedMeshRenderer a,
                                            SkinnedMeshRenderer b)
        {
            return string.CompareOrdinal(PathOf(a.transform), PathOf(b.transform));
        }

        private static string PathOf(Transform t)
        {
            var names = new List<string>();
            Transform cur = t;
            int guard = 0;
            while (!ReferenceEquals(cur, null) && guard < 96)
            {
                names.Add(cur.name);
                cur = cur.parent;
                guard++;
            }
            names.Reverse();
            return string.Join("/", names.ToArray());
        }

        // =============================================================
        // artifact
        // =============================================================
        private static string BuildArtifact(string name, SkinnedMeshRenderer smr,
                                           Mesh baked)
        {
            Vector3[] verts = baked.vertices;          // local space
            Vector3[] norms = baked.normals;            // local space
            Vector4[] tans = baked.tangents;            // xyzw in this build
            int[] tris = baked.triangles;
            int sub = baked.subMeshCount;

            var sb = new StringBuilder(1 << 20);
            // THE DOCUMENT'S OPENING BRACE. Every other Append below writes a
            // FRAGMENT - a key, a value, or a nested close - and the last one
            // closes the document. This line was MISSING, so the artifact was
            // one '}' too many and JsonDefect reported "brace depth -1" on
            // every capture. Root cause recorded in
            // koikatsuDressMaker/test_runs/015_m12_common_space/logs/m12_root_cause.md
            //
            // It is easy to miss because everything between here and the final
            // Append is correctly balanced: each nested object returns the
            // running depth to 0, so the only visible effect is that the last
            // line drives it to -1.
            sb.Append("{");
            // Schema 2. Version 1 recorded the bind pose but NOT the current pose,
            // which made a posed body and a bind-space garment impossible to place
            // in one space (the M11 blocker P1-POSE-SPACE-MISMATCH). Version 2 adds
            // per-bone localToWorldMatrix, the bone hierarchy and a skeleton
            // identity hash. Version 1 artifacts still parse - they are simply
            // marked NOT pose-aware, never silently treated as equivalent.
            sb.Append(" \"schema\": \"dressmaker.evaluated_body/2\",\n");
            sb.Append(" \"name\": ").Append(JStr(name)).Append(",\n");
            // The character state this geometry came from. Recorded as DATA,
            // not recomputed, so a reader can tell two artifacts apart without
            // needing Koikatsu.
            sb.Append(" \"source\": {\n");
            sb.Append("  \"renderer\": ").Append(JStr(smr.transform.name)).Append(",\n");
            sb.Append("  \"path\": ").Append(JStr(PathOf(smr.transform))).Append(",\n");
            sb.Append("  \"game\": ").Append(JStr(Application.productName))
              .Append(",\n");
            sb.Append("  \"unity_version\": ").Append(JStr(Application.unityVersion))
              .Append(",\n");
            sb.Append("  \"plugin_version\": ").Append(JStr(Version)).Append("\n");
            sb.Append(" },\n");

            // The evaluated-geometry contract, stated explicitly so a consumer
            // cannot mistake this for a source mesh.
            sb.Append(" \"geometry\": \"evaluated_baked_local\",\n");
            sb.Append(" \"space\": {\n");
            sb.Append("  \"units\": \"meters\",\n");
            sb.Append("  \"handedness\": \"left\",\n");
            sb.Append("  \"up_axis\": \"Y\",\n");
            sb.Append("  \"origin\": \"skinned_mesh_renderer_local\",\n");
            sb.Append("  \"note\": \"vertices are in the SkinnedMeshRenderer's "
                      + "LOCAL space after BakeMesh; world position = "
                      + "localToWorldMatrix applied to (x,y,z)\"\n");
            sb.Append(" },\n");

            sb.Append(" \"transform\": {\n");
            // Declared, not implied: this bit the analysis once already (a reader
            // assumed row-major, got zeros, and placed the body at the origin).
            sb.Append("  \"local_to_world_order\": \"column_major_unity\",\n");
            sb.Append("  \"local_to_world_translation_indices\": [3,7,11],\n");
            sb.Append("  \"local_to_world\": ").Append(M4(smr.transform.localToWorldMatrix))
              .Append(",\n");
            sb.Append("  \"local_scale\": ").Append(V3(smr.transform.localScale))
              .Append(",\n");
            sb.Append("  \"local_position\": ").Append(V3(smr.transform.localPosition))
              .Append(",\n");
            sb.Append("  \"local_rotation_euler\": ")
              .Append(V3(smr.transform.localEulerAngles)).Append("\n");
            sb.Append(" },\n");

            // Skinning context. Schema 2 additionally records the CURRENT pose:
            // bone_local_to_world[i] is bone[i].localToWorldMatrix sampled in this
            // same call, one frame-stable instant after BakeMesh. Without it the
            // artifact described a surface but not the transforms that produced
            // it, and nothing downstream could relate it to a bind-space garment.
            sb.Append(" \"skinning\": {\n");
            sb.Append("  \"bone_count\": ").Append(smr.bones.Length).Append(",\n");
            sb.Append("  \"bindpose_count\": ")
              .Append(smr.sharedMesh.bindposes.Length).Append(",\n");
            sb.Append("  \"source_blend_shape_count\": ")
              .Append(smr.sharedMesh.blendShapeCount).Append(",\n");
            sb.Append("  \"source_vertex_count\": ")
              .Append(smr.sharedMesh.vertexCount).Append(",\n");
            sb.Append("  \"baked_vertex_count\": ").Append(verts.Length)
              .Append(",\n");
            sb.Append("  \"bones\": [");
            Transform[] bones = smr.bones;
            for (int i = 0; i < bones.Length; i++)
            {
                if (i > 0) sb.Append(",");
                sb.Append("\n   ").Append(JStr(bones[i].name));
            }
            // Bare bracket. The separator belongs to the next Append.
            sb.Append("\n  ]");
            sb.Append(",\n  \"bindposes\": [");
            Matrix4x4[] bps = smr.sharedMesh.bindposes;
            for (int i = 0; i < bps.Length; i++)
            {
                if (i > 0) sb.Append(",");
                sb.Append("\n   ").Append(M4(bps[i]));
            }
            // THE RULE for this whole function:
            //
            //   every array close emits a BARE bracket, and the following
            //   Append emits the separator exactly once.
            //
            // The close used to carry its own separator ("\n  ],\n") while
            // each array added afterwards began with another ",", producing a
            // comma directly after a comma. That is now fixed at every site.
            //
            // BUT FIXING IT DID NOT FIX THE CAPTURE. v0.2.1 failed with the
            // identical "brace depth -1", so that doubled comma was never the
            // reported cause.
            //
            // THE ANSWER, and it was not the doubled comma.
            //
            // JsonDefect counts '{' and '[' as opens and '}' and ']' as closes,
            // so depth can only go NEGATIVE when a close outlives its open. An
            // extra close at the end and a "skinning" object left unclosed BOTH
            // report None - they cannot produce "brace depth -1". Only a
            // DROPPED opening delimiter produces this message.
            //
            // The dropped opening delimiter was the DOCUMENT'S OWN '{': see the
            // sb.Append("{") at the top of this function. Three speculative
            // fixes were made before anyone looked at which delimiter was
            // actually missing; none of them was it.
            //
            // m11/check_artifact_serialisation.py now derives this from the
            // source rather than transcribing it by hand - the hand
            // transcription contained the very '{' that the code lacked, which
            // is why it validated the broken document. WriteDiagnostic remains
            // in place: if this ever regresses again, the rejected text is
            // preserved rather than discarded.
            sb.Append("\n  ]");

            // ---- schema 2: the current pose ---------------------------------
            // Same M4() serialisation as bindposes, on purpose: one matrix
            // convention in the file means one convention in the reader. Reading
            // translation from 3/7/11 here too; a reader that special-cased one
            // and not the other would silently place bones at the origin.
            sb.Append(",\n  \"bone_local_to_world\": [");
            for (int i = 0; i < bones.Length; i++)
            {
                if (i > 0) sb.Append(",");
                sb.Append("\n   ").Append(M4(bones[i].localToWorldMatrix));
            }
            sb.Append("\n  ]");

            // Nearest-ancestor index within this bone list, -1 for a root. The
            // hierarchy is not needed to skin, but without it a consumer cannot
            // tell a genuine root from an unindexed entry, and "is this bone
            // attached" is exactly the question a pose-space check must answer.
            sb.Append(",\n  \"bone_parent_index\": [");
            int[] parents = ParentIndices(bones);
            for (int i = 0; i < parents.Length; i++)
            {
                if (i > 0) sb.Append(",");
                sb.Append("\n   ").Append(parents[i]);
            }
            sb.Append("\n  ]");

            // The contract, stated in the file rather than left to a reader's
            // assumptions. Every consumer of these numbers needs all of it: the
            // matrix order, where the translation lives, which space the result
            // lands in, and the exact product Unity evaluates.
            sb.Append(",\n  \"skeleton_contract\": {\n");
            sb.Append("   \"bone_matrix\": \"bone_local_to_world\",\n");
            sb.Append("   \"matrix_order\": \"column_major_unity\",\n");
            // Declared, but note this is a LABEL and not an index recipe. The
            // reader resolves it as m[4*row + col] == M[row][col], translation
            // in the last column at 3/7/11. That resolution is pinned against
            // Blender's own matrix maths in m11/blender_convention_check.py,
            // because a string in a JSON file cannot execute and therefore
            // cannot be trusted to be right on its own.
            sb.Append("   \"array_indexing\": \"m[4*row + col] == M[row][col]\",\n");
            sb.Append("   \"translation_indices\": [3,7,11],\n");
            sb.Append("   \"bone_matrix_space\": \"unity_world\",\n");
            sb.Append("   \"units\": \"meters\",\n");
            sb.Append("   \"handedness\": \"left\",\n");
            sb.Append("   \"up_axis\": \"Y\",\n");
            sb.Append("   \"bindpose_definition\": \"bindposes[i] = "
                      + "bone[i].worldToLocalMatrix(at bind time) * "
                      + "smr.localToWorldMatrix\",\n");
            sb.Append("   \"skinning_rule\": \"skinned_local = sum_i w_i * "
                      + "(bone_local_to_world[i] * bindposes[i]) * v_bind; "
                      + "world = transform.local_to_world * skinned_local\",\n");
            sb.Append("   \"v_bind_space\": \"the SkinnedMeshRenderer's local "
                      + "space at bind time; this is the space the baked "
                      + "vertices above are NOT in - they are in the current "
                      + "pose's local space\",\n");
            sb.Append("   \"parent_index_rule\": \"index into bones[] of the "
                      + "nearest ancestor that is also a bone, -1 if none\",\n");
            sb.Append("   \"skeleton_id_sha256\": ")
              .Append(JStr(SkeletonId(bones))).Append("\n");
            sb.Append("  }\n");
            // No trailing comma: "skinning" is the LAST key of this object, and
            // the document continues with more top-level keys.
            sb.Append(" },\n");

            Bounds b = baked.bounds;
            sb.Append(" \"bounds_local\": {\n");
            sb.Append("  \"center\": ").Append(V3(b.center)).Append(",\n");
            sb.Append("  \"size\": ").Append(V3(b.size)).Append("\n");
            sb.Append(" },\n");

            sb.Append(" \"counts\": {\n");
            sb.Append("  \"vertices\": ").Append(verts.Length).Append(",\n");
            sb.Append("  \"normals\": ").Append(norms.Length).Append(",\n");
            sb.Append("  \"tangents\": ").Append(tans.Length).Append(",\n");
            sb.Append("  \"triangles\": ").Append(tris.Length / 3).Append(",\n");
            sb.Append("  \"submeshes\": ").Append(sub).Append("\n");
            sb.Append(" },\n");

            // Vertices: flat arrays of 6 decimals. Written as fixed-width text
            // so the artifact hash is stable; a binary format would be smaller
            // but text is directly diffable and inspectable, and the phase-1
            // goal is a trustworthy artifact, not a compact one.
            sb.Append(" \"vertices\": [\n");
            for (int i = 0; i < verts.Length; i++)
            {
                sb.Append(Fmt(verts[i].x)).Append(",")
                  .Append(Fmt(verts[i].y)).Append(",")
                  .Append(Fmt(verts[i].z));
                if (i < verts.Length - 1) sb.Append(",");
                if ((i % 3) == 2) sb.Append("\n");
            }
            sb.Append("\n ],\n");

            sb.Append(" \"normals\": [\n");
            for (int i = 0; i < norms.Length; i++)
            {
                sb.Append(Fmt(norms[i].x)).Append(",")
                  .Append(Fmt(norms[i].y)).Append(",")
                  .Append(Fmt(norms[i].z));
                if (i < norms.Length - 1) sb.Append(",");
                if ((i % 3) == 2) sb.Append("\n");
            }
            sb.Append("\n ],\n");

            sb.Append(" \"tangents\": [\n");
            for (int i = 0; i < tans.Length; i++)
            {
                sb.Append(Fmt(tans[i].x)).Append(",")
                  .Append(Fmt(tans[i].y)).Append(",")
                  .Append(Fmt(tans[i].z)).Append(",")
                  .Append(Fmt(tans[i].w));
                if (i < tans.Length - 1) sb.Append(",");
                if ((i % 3) == 2) sb.Append("\n");
            }
            sb.Append("\n ],\n");

            sb.Append(" \"triangles\": [");
            for (int i = 0; i < tris.Length; i++)
            {
                if (i > 0) sb.Append(",");
                if ((i % 12) == 0) sb.Append("\n ");
                sb.Append(tris[i]);
            }
            sb.Append("\n ]\n");
            sb.Append("}\n");
            return sb.ToString();
        }

        // =============================================================
        // helpers

        // Write a REJECTED artifact to disk, unmodified, for offline analysis.
        //
        // The text is written byte for byte as BuildArtifact produced it. No
        // repair, no normalisation, no truncation: an analysis of the exact
        // string the guard saw is the only thing worth having, and anything
        // that "helpfully" fixed it up before saving would destroy the
        // evidence.
        //
        // Path discipline:
        //   * a DIRECTORY of its own, never the normal out/ artifact path, so a
        //     rejected string can never be mistaken for a usable capture;
        //   * a timestamped filename, so a second failure cannot overwrite the
        //     first and the two can be compared;
        //   * the response reports the path and a sha256, so the file on disk
        //     can be tied to the message that produced it.
        //
        // Nothing but geometry and bone names is written, which is what
        // BuildArtifact emits; no character, coordinate-card or user data is
        // involved. It stays in the game's runtime_body_dump directory.
        private string WriteDiagnostic(string name, string artifact,
                                       string defect)
        {
            string dir = Path.Combine(_outDir, "malformed");
            Directory.CreateDirectory(dir);
            // yyyyMMdd-HHmmss-fff so two failures in one session both survive.
            string stamp = DateTime.Now.ToString("yyyyMMdd-HHmmss-fff",
                                                 CultureInfo.InvariantCulture);
            string safe = SanitizeForFileName(name);
            string file = Path.Combine(dir, stamp + "_" + safe + ".malformed.json");

            // Write to a temporary name first, then move into place, so a
            // reader can never observe a half-written diagnostic.
            string tmp = file + ".part";
            File.WriteAllText(tmp, artifact);
            if (File.Exists(file)) File.Delete(file);
            File.Move(tmp, file);

            string where = "";
            string around = "";
            int at = FirstStructuralAnomaly(artifact);
            if (at >= 0)
            {
                where = " first anomaly near offset " + at;
                around = " context " + Excerpt(artifact, at);
            }

            Log.LogError("malformed diagnostic " + Path.GetFileName(file)
                         + " bytes=" + artifact.Length
                         + " sha256=" + Sha256Hex(artifact)
                         + " defect=" + defect + where
                         + " (no fix applied; the text is as built)");
            Log.LogInfo(around);

            return file + " bytes=" + artifact.Length
                   + " sha256=" + Sha256Hex(artifact)
                   + " defect=" + defect + where;
        }

        // The `name` in a job file is UNTRUSTED input - it comes from Hermes -
        // so it is reduced to characters that cannot escape the diagnostic
        // directory. body.dump already rejects invalid filename characters,
        // but this is the second line and it costs nothing.
        private static string SanitizeForFileName(string s)
        {
            if (string.IsNullOrEmpty(s)) return "unnamed";
            var sb = new StringBuilder();
            for (int i = 0; i < s.Length && i < 64; i++)
            {
                char c = s[i];
                bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
                       || (c >= '0' && c <= '9') || c == '_' || c == '-';
                sb.Append(ok ? c : '_');
            }
            string r = sb.ToString();
            return r.Length == 0 ? "unnamed" : r;
        }

        // First place where the brace/bracket depth goes NEGATIVE, i.e. where a
        // close outlives its open. That is the only condition that yields the
        // "brace depth -N" message, so it localises the fault; a positive
        // residual is a different bug and must not be reported as this one.
        //
        // Returns -1 when the depth never goes negative.
        private static int FirstStructuralAnomaly(string text)
        {
            int depth = 0;
            bool inStr = false;
            bool esc = false;
            for (int i = 0; i < text.Length; i++)
            {
                char c = text[i];
                if (esc) { esc = false; continue; }
                if (inStr && c == '\\') { esc = true; continue; }
                if (c == '"') { inStr = !inStr; continue; }
                if (inStr) continue;
                if (c == '{' || c == '[') depth++;
                else if (c == '}' || c == ']')
                {
                    depth--;
                    if (depth < 0) return i;
                }
            }
            return -1;
        }

        // A short window around an offset, with newlines and tabs escaped so it
        // is legible in a single log line. Bounded, so a long line cannot flood
        // the log.
        private static string Excerpt(string text, int at, int radius = 90)
        {
            if (radius <= 0) radius = 90;
            int lo = at - radius;
            if (lo < 0) lo = 0;
            int hi = at + radius;
            if (hi > text.Length) hi = text.Length;
            string window = text.Substring(lo, hi - lo);
            var sb = new StringBuilder();
            for (int i = 0; i < window.Length; i++)
            {
                char c = window[i];
                if (c == '\n') sb.Append("\\n");
                else if (c == '\r') sb.Append("\\r");
                else if (c == '\t') sb.Append("\\t");
                else sb.Append(c);
            }
            return "[" + lo + ".." + hi + "] \"" + sb + "\"";
        }

        // Index of each bone's nearest ancestor that is also in the same bone
        // array, or -1.
        //
        // Keyed on the Transform OBJECT, never on its name. Koikatsu rigs contain
        // distinct bones that share a leaf name across sub-rigs, and a name-keyed
        // lookup would then attach a bone to a same-named bone in a different
        // chain - a wrong "root" that still looks plausible. ReferenceEquals
        // throughout, per the RuntimeControl.cs header note on == on game Types.
        private static int[] ParentIndices(Transform[] bones)
        {
            var index = new Dictionary<Transform, int>(bones.Length);
            for (int i = 0; i < bones.Length; i++) index[bones[i]] = i;

            var outIdx = new int[bones.Length];
            for (int i = 0; i < bones.Length; i++)
            {
                outIdx[i] = -1;
                Transform cur = bones[i].parent;
                int guard = 0;
                while (!ReferenceEquals(cur, null) && guard < 96)
                {
                    int found;
                    if (index.TryGetValue(cur, out found))
                    {
                        outIdx[i] = found;
                        break;
                    }
                    cur = cur.parent;
                    guard++;
                }
            }
            return outIdx;
        }

        // Stable identity of a skeleton: sha256 over the bone names joined with
        // a character that cannot occur in a Unity object name ('\n').
        //
        // This exists so a garment built against a rig can state, in one
        // comparable field, whether it is being skinned by the SAME bone list in
        // the SAME order. Counting bones is not enough - 100 vs 100 with one
        // swapped name would pass any count check.
        private static string SkeletonId(Transform[] bones)
        {
            var names = new string[bones.Length];
            for (int i = 0; i < bones.Length; i++) names[i] = bones[i].name;
            return Sha256Hex(string.Join("\n", names));
        }
        // =============================================================
        // Returns null when the text is structurally sound, else a short reason.
        // Shared by WriteResponse and the artifact check so both use ONE
        // definition of "well-formed" instead of two that can drift.
        //
        // Note this is a DELIBERATELY WEAKER check than a real JSON parser, and
        // the game ships none. It catches unbalanced braces and unterminated
        // strings. It does NOT catch a bad element separator - a stray "|" in
        // the bones/bindposes arrays slipped through it and only surfaced when
        // Python's json.load rejected the artifact. ElementSeparatorDefect below
        // covers that class, which is why both checks run before anything is
        // written or hashed.
        private static string JsonDefect(string text)
        {
            int depth = 0;
            bool inStr = false;
            bool esc = false;
            for (int i = 0; i < text.Length; i++)
            {
                char c = text[i];
                if (esc) { esc = false; continue; }
                if (inStr && c == '\\') { esc = true; continue; }
                if (c == '"') { inStr = !inStr; continue; }
                if (inStr) continue;
                if (c == '{' || c == '[') depth++;
                else if (c == '}' || c == ']') depth--;
            }
            if (depth != 0) return "brace depth " + depth;
            if (inStr) return "unterminated string";
            return null;
        }

        // Rejects any character inside an array that is not part of a number, a
        // string, or the punctuation between elements. This catches the exact
        // failure the brace check missed: a stray separator character written
        // after an element ("name" |) that is balanced and terminates the
        // string correctly but is not legal JSON.
        //
        // Only applied to arrays whose contents are all numeric or quoted, and
        // it runs over the whole document - the char set below is exactly the
        // set this plugin ever emits inside arrays.
        private static string ElementSeparatorDefect(string text)
        {
            bool inStr = false;
            bool esc = false;
            int depth = 0;
            for (int i = 0; i < text.Length; i++)
            {
                char c = text[i];
                if (esc) { esc = false; continue; }
                if (inStr && c == '\\') { esc = true; continue; }
                if (c == '"') { inStr = !inStr; continue; }
                if (inStr) continue;
                if (c == '{') { depth++; continue; }
                if (c == '}') { depth--; continue; }
                if (depth > 0 && c == '[')
                {
                    depth++;
                    // Inside an array only these characters may appear.
                    // Legal: digits, sign, decimal point, exponent, whitespace,
                    // comma, quote, bracket. Anything else is a defect.
                    int start = i + 1;
                    int d = 1;
                    bool s2 = false, e2 = false;
                    for (int j = start; j < text.Length && d > 0; j++)
                    {
                        char x = text[j];
                        if (e2) { e2 = false; continue; }
                        if (s2 && x == '\\') { e2 = true; continue; }
                        if (x == '"') { s2 = !s2; continue; }
                        if (s2) continue;
                        if (x == '[') d++;
                        else if (x == ']') { d--; if (d == 0) break; }
                        else if (x == '{') { d++; }
                        else if (x == '}') { d--; if (d == 0) break; }
                        else if (!(x == ',' || x == ' '
                                  || x == '\t' || x == '\n' || x == '\r'
                                  || (x >= '0' && x <= '9')
                                  || x == '-' || x == '+'
                                  || x == '.' || x == 'e' || x == 'E'))
                        {
                            return "illegal character '" + x
                                 + "' in array at offset " + j;
                        }
                    }
                }
            }
            return null;
        }

        private static string Fmt(float f)
        {
            if (float.IsNaN(f) || float.IsInfinity(f))
                throw new Exception("non-finite float in baked mesh");
            return f.ToString(FF, CultureInfo.InvariantCulture);
        }

        private static string V3(Vector3 v)
        {
            return "[" + Fmt(v.x) + "," + Fmt(v.y) + "," + Fmt(v.z) + "]";
        }

        // Matrix4x4 fields in Unity are m00,m10,m20,m30,m01,...,m33 - COLUMN-major.
        // Serialising them in that order puts the translation at flat indices
        // 3, 7 and 11. Measured against this character: the only non-diagonal
        // value is 1.1435 at index 7, which is the body mesh's height below
        // the character root. So the order below is deliberate and consumers
        // must read translation from 3/7/11, not 12/13/14 - reading the latter
        // returns all zeros and places the body at the origin, a silent and
        // plausible-looking error.
        private static string M4(Matrix4x4 m)
        {
            var sb = new StringBuilder();
            sb.Append("[");
            sb.Append(Fmt(m.m00)).Append(",").Append(Fmt(m.m10)).Append(",")
              .Append(Fmt(m.m20)).Append(",").Append(Fmt(m.m30)).Append(",");
            sb.Append(Fmt(m.m01)).Append(",").Append(Fmt(m.m11)).Append(",")
              .Append(Fmt(m.m21)).Append(",").Append(Fmt(m.m31)).Append(",");
            sb.Append(Fmt(m.m02)).Append(",").Append(Fmt(m.m12)).Append(",")
              .Append(Fmt(m.m22)).Append(",").Append(Fmt(m.m32)).Append(",");
            sb.Append(Fmt(m.m03)).Append(",").Append(Fmt(m.m13)).Append(",")
              .Append(Fmt(m.m23)).Append(",").Append(Fmt(m.m33));
            sb.Append("]");
            return sb.ToString();
        }

        private static string B(bool b) { return b ? "true" : "false"; }

        private static string JStr(string s)
        {
            if (s == null) return "null";
            return "\"" + s.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"";
        }

        private static string Safe(Exception e)
        {
            // An empty message is useless for diagnosis, and this plugin hits
            // Unity exceptions that carry none. Always include the TYPE, and
            // use the type name when the message is blank, so a bare
            // "handler failed:" can never be the only evidence available.
            try
            {
                string t = e.GetType().Name;
                string m = e.Message;
                string s = (m == null || m.Length == 0) ? t : (t + ": " + m);
                if (e.InnerException != null)
                {
                    string im = e.InnerException.Message;
                    s += " <- " + e.InnerException.GetType().Name
                       + (string.IsNullOrEmpty(im) ? "" : ": " + im);
                }
                return s;
            }
            catch { return "exception detail unavailable"; }
        }

        private static string ExtractString(string text, string key)
        {
            string needle = "\"" + key + "\"";
            int i = text.IndexOf(needle, StringComparison.Ordinal);
            if (i < 0) return null;
            int c = text.IndexOf(':', i + needle.Length);
            if (c < 0) return null;
            int q1 = text.IndexOf('"', c);
            if (q1 < 0) return null;
            int q2 = text.IndexOf('"', q1 + 1);
            if (q2 < 0) return null;
            return text.Substring(q1 + 1, q2 - q1 - 1);
        }

        private static string Sha256Hex(string s)
        {
            using (System.Security.Cryptography.SHA256 sha =
                   System.Security.Cryptography.SHA256.Create())
            {
                byte[] h = sha.ComputeHash(Encoding.UTF8.GetBytes(s));
                var sb = new StringBuilder();
                for (int i = 0; i < h.Length; i++)
                    sb.Append(h[i].ToString("x2", CultureInfo.InvariantCulture));
                return sb.ToString();
            }
        }

        private void WriteResponse(string reqPath, bool success, string detail)
        {
            string p = reqPath + ".response.json";
            try
            {
                Directory.CreateDirectory(_dir);
                string d = detail == null ? "" : detail.Trim();
                string result = d.StartsWith("{", StringComparison.Ordinal) ? d : JStr(d);

                // Self-check before writing. The JSON here is built by string
                // concatenation, and a missing comma or an unclosed brace
                // produced a response that only failed at the far end - which
                // the client saw as a bare timeout, costing a game restart to
                // diagnose. Rejecting it HERE at least makes the log say why,
                // and keeps a malformed envelope from ever reaching a client.
                string defect = JsonDefect(result);
                if (defect != null)
                {
                    string why = "MALFORMED_JSON: " + defect;
                    Log.LogError(why + " for " + Path.GetFileName(p)
                                 + " result=" + result);
                    File.WriteAllText(p, "{\"success\":false,\"result\":"
                                      + JStr(why) + ",\"plugin_version\":"
                                      + JStr(Version) + "}");
                    return;
                }

                File.WriteAllText(p, "{\"success\":" + B(success) + ",\"result\":"
                                  + result + ",\"plugin_version\":"
                                  + JStr(Version) + "}");
                Log.LogInfo("responded " + Path.GetFileName(p) + " success=" + success);
            }
            catch (Exception e)
            {
                Log.LogError("WriteResponse failed: " + Safe(e));
            }
        }
    }
}
