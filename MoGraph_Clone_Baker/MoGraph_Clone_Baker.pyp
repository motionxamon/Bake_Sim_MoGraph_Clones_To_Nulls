import os
import tempfile
import traceback

import c4d
import c4d.bitmaps

PLUGIN_ID = 1069174
PLUGIN_NAME = "MoGraph Clone Baker"
PLUGIN_VERSION = "1.2"
LAYOUT_LOG = os.path.join(tempfile.gettempdir(), "MoGraph_Clone_Baker_layout.log")


IDC_SOURCE_LABEL = 1000
IDC_USE_PROJECT_RANGE = 1001
IDC_START_FRAME = 1002
IDC_END_FRAME = 1003
IDC_CLEAN_KEYS = 1004
IDC_VARIABLE_COUNT = 1005
IDC_BAKE = 1011
IDC_STATUS = 1012
IDC_RENAME = 1013
IDC_NAME_PREFIX = 1014
IDC_STATIC_START = 3000

KEY_HOLD_MIN_FRAMES = 5
POS_TOLERANCE = 0.001
ROT_TOLERANCE = 0.0001
SCALE_TOLERANCE = 0.0001


def _friendly_prefix(value):
    value = (value or "Clone").strip()
    cleaned = []
    for char in value:
        if char.isalnum() or char == "_":
            cleaned.append(char)
        else:
            cleaned.append("_")

    result = "".join(cleaned).strip("_")
    return result or "Clone"


def _component_desc(vector_id, component_id):
    return c4d.DescID(
        c4d.DescLevel(vector_id, c4d.DTYPE_VECTOR, 0),
        c4d.DescLevel(component_id, c4d.DTYPE_REAL, 0),
    )


POS_IDS = (
    _component_desc(c4d.ID_BASEOBJECT_REL_POSITION, c4d.VECTOR_X),
    _component_desc(c4d.ID_BASEOBJECT_REL_POSITION, c4d.VECTOR_Y),
    _component_desc(c4d.ID_BASEOBJECT_REL_POSITION, c4d.VECTOR_Z),
)
ROT_IDS = (
    _component_desc(c4d.ID_BASEOBJECT_REL_ROTATION, c4d.VECTOR_X),
    _component_desc(c4d.ID_BASEOBJECT_REL_ROTATION, c4d.VECTOR_Y),
    _component_desc(c4d.ID_BASEOBJECT_REL_ROTATION, c4d.VECTOR_Z),
)
SCALE_IDS = (
    _component_desc(c4d.ID_BASEOBJECT_REL_SCALE, c4d.VECTOR_X),
    _component_desc(c4d.ID_BASEOBJECT_REL_SCALE, c4d.VECTOR_Y),
    _component_desc(c4d.ID_BASEOBJECT_REL_SCALE, c4d.VECTOR_Z),
)


def _insert_key(obj, desc_id, value, time):
    obj[desc_id] = value

    if hasattr(obj, "InsertKeyframe"):
        obj.InsertKeyframe(desc_id, time)
        return

    track = obj.FindCTrack(desc_id)
    if track is None:
        track = c4d.CTrack(obj, desc_id)
        obj.InsertTrackSorted(track)

    curve = track.GetCurve()
    result = curve.AddKey(time)
    result["key"].SetValue(curve, value)


def _safe_length(vector):
    length = vector.GetLength()
    return length if length > 0.000001 else 1.0


def _decompose_matrix(matrix):
    scale = c4d.Vector(
        _safe_length(matrix.v1),
        _safe_length(matrix.v2),
        _safe_length(matrix.v3),
    )

    rotation_matrix = c4d.Matrix(matrix)
    rotation_matrix.v1 = rotation_matrix.v1 / scale.x
    rotation_matrix.v2 = rotation_matrix.v2 / scale.y
    rotation_matrix.v3 = rotation_matrix.v3 / scale.z

    try:
        rotation = c4d.utils.MatrixToHPB(rotation_matrix, c4d.ROTATIONORDER_DEFAULT)
    except TypeError:
        rotation = c4d.utils.MatrixToHPB(rotation_matrix)

    return matrix.off, rotation, scale


def _matrix_to_values(matrix):
    position, rotation, scale = _decompose_matrix(matrix)
    return (
        position.x,
        position.y,
        position.z,
        rotation.x,
        rotation.y,
        rotation.z,
        scale.x,
        scale.y,
        scale.z,
    )


def _same_values(a, b, pos_tol, rot_tol, scale_tol):
    tolerances = (
        pos_tol,
        pos_tol,
        pos_tol,
        rot_tol,
        rot_tol,
        rot_tol,
        scale_tol,
        scale_tol,
        scale_tol,
    )
    return all(abs(left - right) <= tolerance for left, right, tolerance in zip(a, b, tolerances))


def _append_run(target, run, hold_min_frames):
    if len(run) >= hold_min_frames:
        target.append(run[0])
        if run[-1][0] != run[0][0]:
            target.append(run[-1])
    else:
        target.extend(run)


def _compress_samples(samples, hold_min_frames, pos_tol, rot_tol, scale_tol):
    if len(samples) <= 2 or hold_min_frames <= 1:
        return samples

    compressed = []
    run = [samples[0]]

    for sample in samples[1:]:
        if _same_values(run[-1][2], sample[2], pos_tol, rot_tol, scale_tol):
            run.append(sample)
            continue

        _append_run(compressed, run, hold_min_frames)
        run = [sample]

    _append_run(compressed, run, hold_min_frames)
    return compressed


def _set_psr_value_keys(obj, values, time):
    for desc_id, value in zip(POS_IDS, values[0:3]):
        _insert_key(obj, desc_id, value, time)

    for desc_id, value in zip(ROT_IDS, values[3:6]):
        _insert_key(obj, desc_id, value, time)

    for desc_id, value in zip(SCALE_IDS, values[6:9]):
        _insert_key(obj, desc_id, value, time)


def _zero_scale_values(values):
    return (
        values[0],
        values[1],
        values[2],
        values[3],
        values[4],
        values[5],
        0.0,
        0.0,
        0.0,
    )


def _evaluate_document(doc, time):
    doc.SetTime(time)
    try:
        c4d.GeSyncMessage(c4d.EVMSG_TIMECHANGED)
    except Exception:
        pass
    doc.ExecutePasses(None, True, True, True, c4d.BUILDFLAGS_NONE)


def _is_sample_object(obj):
    if obj is None:
        return False
    return obj.GetType() != c4d.Onull


def _collect_global_matrices(root, parent_matrix=None):
    if parent_matrix is None:
        parent_matrix = c4d.Matrix()

    result = []
    obj = root
    while obj is not None:
        matrix = parent_matrix * obj.GetMl()
        if _is_sample_object(obj):
            result.append((obj.GetName(), matrix))

        child = obj.GetDown()
        if child is not None:
            result.extend(_collect_global_matrices(child, matrix))

        obj = obj.GetNext()

    return result


def _current_state_to_object(doc, source):
    command = getattr(c4d, "MCOMMAND_CURRENTSTATETOOBJECT", None)
    if command is None:
        command = getattr(c4d, "MCOMMAND_MAKEEDITABLE", None)
    if command is None:
        return None

    try:
        result = c4d.utils.SendModelingCommand(
            command=command,
            list=[source],
            mode=c4d.MODELINGCOMMANDMODE_ALL,
            doc=doc,
        )
    except Exception:
        return None

    if isinstance(result, list):
        return result
    if result:
        return [source]
    return None


def _sample_frame(doc, source, time):
    _evaluate_document(doc, time)
    result = _current_state_to_object(doc, source)
    if not result:
        return []

    samples = []
    for root in result:
        samples.extend(_collect_global_matrices(root))
    return samples


def _make_null(name, parent):
    obj = c4d.BaseObject(c4d.Onull)
    obj.SetName(name)
    obj.InsertUnderLast(parent)
    return obj


def _ensure_cineware_children_tag(obj):
    if obj is None:
        return None

    tag = obj.GetTag(c4d.Tcineware)
    if tag is None:
        tag = c4d.BaseTag(c4d.Tcineware)
        if tag is None:
            return None
        obj.InsertTag(tag)

    tag[c4d.COMP3DTAG_CHILDREN] = True
    return tag


def _write_track_keys(nulls, sampled_values, options, status_callback=None):
    original_key_count = sum(len(samples) for samples in sampled_values)
    compressed_key_count = 0

    for index, null in enumerate(nulls):
        if options["clean_keys"]:
            final_samples = _compress_samples(
                sampled_values[index],
                KEY_HOLD_MIN_FRAMES,
                POS_TOLERANCE,
                ROT_TOLERANCE,
                SCALE_TOLERANCE,
            )
        else:
            final_samples = sampled_values[index]

        compressed_key_count += len(final_samples)
        for _, time, values in final_samples:
            _set_psr_value_keys(null, values, time)

        progress = int(((index + 1) / float(max(1, len(nulls)))) * 100.0)
        c4d.StatusSetBar(progress)
        message = "Writing keys %d/%d" % (index + 1, len(nulls))
        c4d.StatusSetText("%s: %s" % (PLUGIN_NAME, message))
        if status_callback:
            status_callback(message)

    return original_key_count, compressed_key_count


def _make_baked_root(doc, source):
    root = c4d.BaseObject(c4d.Onull)
    root.SetName("%s_BAKED_NULLS" % source.GetName())
    root.SetMg(c4d.Matrix())
    doc.InsertObject(root)
    doc.AddUndo(c4d.UNDOTYPE_NEWOBJ, root)
    _ensure_cineware_children_tag(root)
    return root


def _make_baked_nulls(doc, source, root, count, options):
    nulls = []
    for index in range(count):
        if options["rename"]:
            null_name = "%s_%03d" % (options["name_prefix"], index + 1)
        else:
            null_name = "%s_%03d" % (source.GetName(), index + 1)

        null = _make_null(null_name, root)
        doc.AddUndo(c4d.UNDOTYPE_NEWOBJ, null)
        nulls.append(null)
    return nulls


def _bake_variable_count(doc, source, options, status_callback=None):
    fps = doc.GetFps()
    start_frame = options["start_frame"]
    end_frame = options["end_frame"]
    original_time = doc.GetTime()

    frame_samples = []
    max_count = 0
    total_frames = max(1, end_frame - start_frame + 1)

    for frame in range(start_frame, end_frame + 1):
        time = c4d.BaseTime(frame, fps)
        samples = _sample_frame(doc, source, time)
        values = [_matrix_to_values(matrix) for _, matrix in samples]
        frame_samples.append((frame, time, values))
        max_count = max(max_count, len(values))

        progress = int(((frame - start_frame + 1) / float(total_frames)) * 100.0)
        c4d.StatusSetBar(progress)
        message = "Scanning frame %d/%d: %d clones" % (frame, end_frame, len(values))
        c4d.StatusSetText("%s: %s" % (PLUGIN_NAME, message))
        if status_callback:
            status_callback(message)

    if max_count <= 0:
        raise RuntimeError("No generated clones were found in the selected frame range.")

    first_live_values = [None for _ in range(max_count)]
    for _, _, values in frame_samples:
        for index, value in enumerate(values):
            if first_live_values[index] is None:
                first_live_values[index] = value

    doc.StartUndo()
    try:
        root = _make_baked_root(doc, source)
        nulls = _make_baked_nulls(doc, source, root, max_count, options)
        sampled_values = [[] for _ in nulls]
        previous_values = list(first_live_values)

        for frame, time, values in frame_samples:
            for index in range(max_count):
                if index < len(values):
                    value = values[index]
                    previous_values[index] = value
                else:
                    fallback = previous_values[index] or first_live_values[index]
                    value = _zero_scale_values(fallback)
                sampled_values[index].append((frame, time, value))

        original_key_count, compressed_key_count = _write_track_keys(
            nulls,
            sampled_values,
            options,
            status_callback,
        )

        doc.SetActiveObject(root, c4d.SELECTION_NEW)
        return root, original_key_count, compressed_key_count

    finally:
        doc.SetTime(original_time)
        doc.EndUndo()
        c4d.StatusClear()
        c4d.EventAdd()


def bake_clones(doc, source, options, status_callback=None):
    fps = doc.GetFps()
    start_frame = options["start_frame"]
    end_frame = options["end_frame"]
    original_time = doc.GetTime()

    if end_frame < start_frame:
        raise ValueError("End frame must be greater than or equal to start frame.")

    if options.get("variable_count"):
        return _bake_variable_count(doc, source, options, status_callback)

    first_samples = _sample_frame(doc, source, c4d.BaseTime(start_frame, fps))
    if not first_samples:
        raise RuntimeError(
            "Current State to Object did not return separate generated clone objects. "
            "If the Cloner is in Multi-Instance mode, switch it to Instance or Render Instance and try again."
        )

    doc.StartUndo()
    try:
        root = _make_baked_root(doc, source)

        nulls = []
        for index, (name, _) in enumerate(first_samples):
            if options["rename"]:
                null_name = "%s_%03d" % (options["name_prefix"], index + 1)
            else:
                null_name = "%s_%03d_%s" % (source.GetName(), index + 1, name)

            null = _make_null(null_name, root)
            doc.AddUndo(c4d.UNDOTYPE_NEWOBJ, null)
            nulls.append(null)

        sampled_values = [[] for _ in nulls]
        total_frames = max(1, end_frame - start_frame + 1)
        for frame in range(start_frame, end_frame + 1):
            time = c4d.BaseTime(frame, fps)
            samples = _sample_frame(doc, source, time)

            for index, (_, matrix) in enumerate(samples[: len(nulls)]):
                sampled_values[index].append((frame, time, _matrix_to_values(matrix)))

            progress = int(((frame - start_frame + 1) / float(total_frames)) * 100.0)
            c4d.StatusSetBar(progress)
            message = "Sampling frame %d/%d" % (frame, end_frame)
            c4d.StatusSetText("%s: %s" % (PLUGIN_NAME, message))
            if status_callback:
                status_callback(message)

        original_key_count, compressed_key_count = _write_track_keys(
            nulls,
            sampled_values,
            options,
            status_callback,
        )

        root.SetName("%s_BAKED_NULLS" % source.GetName())
        doc.SetActiveObject(root, c4d.SELECTION_NEW)
        return root, original_key_count, compressed_key_count

    finally:
        doc.SetTime(original_time)
        doc.EndUndo()
        c4d.StatusClear()
        c4d.EventAdd()


class CloneBakerDialog(c4d.gui.GeDialog):
    def _log_layout_error(self, label):
        try:
            with open(LAYOUT_LOG, "a", encoding="utf-8") as handle:
                handle.write("\n[%s]\n%s\n" % (label, traceback.format_exc()))
        except Exception:
            pass

    def _static(self, text="", flags=c4d.BFH_LEFT):
        self._static_id += 1
        return self.AddStaticText(self._static_id, flags, 0, 0, text)

    def CreateLayout(self):
        try:
            return self._create_layout()
        except Exception:
            self._log_layout_error("CreateLayout")
            try:
                self.AddStaticText(IDC_STATUS, c4d.BFH_SCALEFIT, 0, 0, "Layout error. See temp log.")
            except Exception:
                pass
            return True

    def _create_layout(self):
        self._static_id = IDC_STATIC_START
        self.SetTitle(PLUGIN_NAME)

        self.GroupBegin(2000, c4d.BFH_SCALEFIT, 1, 0, "Source")
        self.AddStaticText(IDC_SOURCE_LABEL, c4d.BFH_SCALEFIT, 0, 0, "Selected object: <none>")
        self.GroupEnd()

        self.GroupBegin(2001, c4d.BFH_SCALEFIT, 2, 0, "Frame Range")
        self.AddCheckbox(IDC_USE_PROJECT_RANGE, c4d.BFH_LEFT, 0, 0, "Use project range")
        self._static("")
        self._static("Start")
        self.AddEditNumberArrows(IDC_START_FRAME, c4d.BFH_SCALEFIT)
        self._static("End")
        self.AddEditNumberArrows(IDC_END_FRAME, c4d.BFH_SCALEFIT)
        self.GroupEnd()

        self.GroupBegin(2002, c4d.BFH_SCALEFIT, 2, 0, "Key Cleanup")
        self.AddCheckbox(IDC_CLEAN_KEYS, c4d.BFH_LEFT, 0, 0, "Clean keys")
        self._static("")
        self.GroupEnd()

        self.GroupBegin(2003, c4d.BFH_SCALEFIT, 2, 0, "Experimental")
        self.AddCheckbox(IDC_VARIABLE_COUNT, c4d.BFH_LEFT, 0, 0, "Variable clone count")
        self._static("")
        self.GroupEnd()

        self.GroupBegin(2004, c4d.BFH_SCALEFIT, 2, 0, "Friendly Names")
        self.AddCheckbox(IDC_RENAME, c4d.BFH_LEFT, 0, 0, "Rename baked Nulls")
        self._static("")
        self._static("Prefix")
        self.AddEditText(IDC_NAME_PREFIX, c4d.BFH_SCALEFIT)
        self.GroupEnd()

        self.AddButton(IDC_BAKE, c4d.BFH_SCALEFIT, 0, 0, "Bake Selected Cloner")
        self.AddStaticText(IDC_STATUS, c4d.BFH_SCALEFIT, 0, 0, "Ready")
        return True

    def InitValues(self):
        try:
            doc = c4d.documents.GetActiveDocument()
            fps = doc.GetFps()
            self.SetBool(IDC_USE_PROJECT_RANGE, True)
            self.SetInt32(IDC_START_FRAME, doc.GetMinTime().GetFrame(fps))
            self.SetInt32(IDC_END_FRAME, doc.GetMaxTime().GetFrame(fps))
            self.SetBool(IDC_CLEAN_KEYS, True)
            self.SetBool(IDC_VARIABLE_COUNT, False)
            self.SetBool(IDC_RENAME, False)
            self.SetString(IDC_NAME_PREFIX, "Clone")
            self._refresh_source_label()
            self._sync_range_enabled()
            self._sync_rename_enabled()
        except Exception:
            self._log_layout_error("InitValues")
        return True

    def Command(self, command_id, msg):
        if command_id == IDC_USE_PROJECT_RANGE:
            self._sync_range_enabled()
            return True

        if command_id == IDC_RENAME:
            self._sync_rename_enabled()
            return True

        if command_id == IDC_BAKE:
            self._run_bake()
            return True

        return True

    def _refresh_source_label(self):
        doc = c4d.documents.GetActiveDocument()
        source = doc.GetActiveObject()
        label = "Selected object: %s" % source.GetName() if source else "Selected object: <none>"
        self.SetString(IDC_SOURCE_LABEL, label)

    def _sync_range_enabled(self):
        use_project = self.GetBool(IDC_USE_PROJECT_RANGE)
        self.Enable(IDC_START_FRAME, not use_project)
        self.Enable(IDC_END_FRAME, not use_project)

    def _sync_rename_enabled(self):
        self.Enable(IDC_NAME_PREFIX, self.GetBool(IDC_RENAME))

    def _get_options(self, doc):
        fps = doc.GetFps()
        if self.GetBool(IDC_USE_PROJECT_RANGE):
            start_frame = doc.GetMinTime().GetFrame(fps)
            end_frame = doc.GetMaxTime().GetFrame(fps)
            self.SetInt32(IDC_START_FRAME, start_frame)
            self.SetInt32(IDC_END_FRAME, end_frame)
        else:
            start_frame = self.GetInt32(IDC_START_FRAME)
            end_frame = self.GetInt32(IDC_END_FRAME)

        name_prefix = _friendly_prefix(self.GetString(IDC_NAME_PREFIX))
        self.SetString(IDC_NAME_PREFIX, name_prefix)
        return {
            "start_frame": start_frame,
            "end_frame": end_frame,
            "clean_keys": self.GetBool(IDC_CLEAN_KEYS),
            "variable_count": self.GetBool(IDC_VARIABLE_COUNT),
            "rename": self.GetBool(IDC_RENAME),
            "name_prefix": name_prefix,
        }

    def _run_bake(self):
        doc = c4d.documents.GetActiveDocument()
        source = doc.GetActiveObject()
        self._refresh_source_label()

        if source is None:
            c4d.gui.MessageDialog("Select the Cloner first.")
            return

        options = self._get_options(doc)
        self.SetString(IDC_STATUS, "Baking...")

        def set_status(text):
            self.SetString(IDC_STATUS, text)

        try:
            _, original_count, final_count = bake_clones(doc, source, options, set_status)
        except Exception as exc:
            self.SetString(IDC_STATUS, "Failed")
            c4d.gui.MessageDialog(str(exc))
            return

        self.SetString(IDC_STATUS, "Done: %d -> %d keys; Cineware tag added" % (original_count, final_count))


class CloneBakerCommand(c4d.plugins.CommandData):
    dialog = None

    def Execute(self, doc):
        if self.dialog is None:
            self.dialog = CloneBakerDialog()
        return self.dialog.Open(c4d.DLG_TYPE_ASYNC, PLUGIN_ID, defaultw=380, defaulth=360)

    def RestoreLayout(self, secret):
        if self.dialog is None:
            self.dialog = CloneBakerDialog()
        return self.dialog.Restore(PLUGIN_ID, secret)


def _load_icon():
    icon_path = os.path.join(os.path.dirname(__file__), "res", "mograph_clone_baker_icon.png")
    if not os.path.isfile(icon_path):
        return None

    bitmap = c4d.bitmaps.BaseBitmap()
    result, _ = bitmap.InitWith(icon_path)
    if result != c4d.IMAGERESULT_OK:
        return None
    return bitmap


if __name__ == "__main__":
    c4d.plugins.RegisterCommandPlugin(
        id=PLUGIN_ID,
        str=PLUGIN_NAME,
        info=0,
        icon=_load_icon(),
        help="Bake generated MoGraph clone transforms to animated Nulls.",
        dat=CloneBakerCommand(),
    )
