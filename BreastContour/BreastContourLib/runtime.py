"""Independent doctor reference and editable contour lifecycle."""
import hashlib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from scipy import ndimage as ndi
import slicer
import vtk
import qt
from vtk.util.numpy_support import vtk_to_numpy, numpy_to_vtk

from .core import atomic_save, check_arrays, parse_ranges

CORRECT_SPACING = (0.11, 0.11, 0.33)

MASK_NAME = "__BreastContourEditableArea"


def matrix_array(matrix):
    return np.array([[matrix.GetElement(i, j) for j in range(4)] for i in range(4)])


def volume_world_matrix(volume):
    matrix = vtk.vtkMatrix4x4()
    volume.GetIJKToRASMatrix(matrix)
    parent = volume.GetParentTransformNode()
    if parent:
        transform = vtk.vtkMatrix4x4()
        if not parent.GetMatrixTransformToWorld(transform):
            raise ValueError("不支持非线性显示变换")
        vtk.vtkMatrix4x4.Multiply4x4(transform,matrix,matrix)
    return matrix


def named_segments(node, include_mask=False):
    result = {}
    segmentation = node.GetSegmentation()
    for index in range(segmentation.GetNumberOfSegments()):
        sid = segmentation.GetNthSegmentID(index)
        name = segmentation.GetSegment(sid).GetName()
        if name == MASK_NAME and not include_mask:
            continue
        if name in result:
            raise ValueError("分段名称重复，无法唯一识别分段：" + name)
        result[name] = sid
    return result


def remove_node(node):
    if node and node.GetScene():
        # Storage/display nodes otherwise accumulate with each case switch.
        storage = node.GetStorageNode() if hasattr(node, "GetStorageNode") else None
        displays = [node.GetNthDisplayNode(i) for i in range(node.GetNumberOfDisplayNodes())] if hasattr(node, "GetNumberOfDisplayNodes") else []
        slicer.mrmlScene.RemoveNode(node)
        if storage and storage.GetScene():
            slicer.mrmlScene.RemoveNode(storage)
        for display in displays:
            if display and display.GetScene():
                slicer.mrmlScene.RemoveNode(display)


def annotation_status(node, ranges, frame_count=None):
    """Classify frame coverage, independent of contour topology and references."""
    occupied = set()
    segmentation = node.GetSegmentation()
    for sid in named_segments(node).values():
        segment = segmentation.GetSegment(sid)
        image = segment.GetRepresentation("Binary labelmap")
        if image is not None and image.GetNumberOfPoints():
            native = vtk_to_numpy(image.GetPointData().GetScalars()).reshape(image.GetDimensions()[::-1])
            frames = np.flatnonzero(np.any(native == segment.GetLabelValue(), axis=(1,2)))
            occupied.update(int(k)+image.GetExtent()[4] for k in frames)
    for item in ranges:
        start = max(0,item.start)
        end = item.end if frame_count is None else min(item.end,frame_count-1)
        if end >= start and sum(start <= k <= end for k in occupied) < end-start+1:
            return "待确认"
    return "已有结果"


def saved_annotation_status(case):
    if case.annotation_exempt:
        return "无需标注"
    if not case.output.exists():
        return "未开始"
    node = None
    try:
        node = slicer.util.loadSegmentation(str(case.output), {"show": False})
        if node is None:
            raise ValueError("无法读取工作标注")
        frame_count = None
        parameter = node.GetSegmentation().GetConversionParameter("Reference image geometry")
        if parameter:
            geometry = slicer.vtkOrientedImageData()
            slicer.vtkSegmentationConverter.DeserializeImageGeometry(parameter,geometry,False)
            frame_count = geometry.GetExtent()[5]+1
        return annotation_status(node,case.ranges,frame_count)
    finally:
        remove_node(node)


class CaseSession:
    def __init__(self, changed=None):
        self.case = self.volume = self.work = self.doctor = self.editor_node = None
        self.standalone = False
        self.fill_preview = None
        self.readonly_opacity = 0.35
        self.read_only = False
        self.view_transform = None
        self.view_preset = False
        self.view_equal = True
        self.view_spacing = None
        self.view_custom_spacing = None
        self.view_ratio = 1.0
        self.shape = None
        self.doctor_frames = np.array([], dtype=int)
        self.dirty = False
        self.changed = changed
        self._observers = []
        self._busy = False
        self.safety_error = None
        self._guard_pending = False
        self._doctor_visible = True
        self._doctor_display_busy = False
        self._doctor_display_pending = False
        self.protect_doctor_display = True
        self._doctor_observed_node = None

    def close(self):
        for obj, tag in self._observers:
            obj.RemoveObserver(tag)
        self._observers.clear()
        self._doctor_observed_node = None
        for node in (self.editor_node, self.work, self.doctor, self.fill_preview, self.volume, self.view_transform):
            remove_node(node)
        self.case = self.work = self.doctor = self.volume = self.editor_node = None
        self.standalone = False
        self.fill_preview = None
        self.readonly_opacity = 0.35
        self.doctor_frames = np.array([], dtype=int)
        self.dirty = False
        self.read_only = False
        self.view_transform = None
        self.view_spacing = self.view_custom_spacing = None
        self.view_preset = False
        self.view_equal, self.view_ratio = True,1.0
        self.shape = None
        self._guard_pending = False
        self._doctor_display_pending = False

    def validate_geometry(self, segmentation):
        reference = vtk.vtkMatrix4x4()
        self.volume.GetIJKToRASMatrix(reference)
        expected = matrix_array(reference)
        # Reference geometry is also checked when present (including empty files).
        parameter = segmentation.GetSegmentation().GetConversionParameter("Reference image geometry")
        if parameter:
            geometry = slicer.vtkOrientedImageData()
            slicer.vtkSegmentationConverter.DeserializeImageGeometry(parameter, geometry, False)
            actual = vtk.vtkMatrix4x4()
            geometry.GetImageToWorldMatrix(actual)
            if not np.allclose(matrix_array(actual), expected, atol=1e-6, rtol=1e-6):
                raise ValueError("分割参考几何与 DCM 不一致，拒绝自动重采样")
            extent = geometry.GetExtent()
            if tuple(extent[2*i+1]-extent[2*i]+1 for i in range(3)) != tuple(self.shape[::-1]):
                raise ValueError("分割参考尺寸与 DCM 不一致")
        for name, sid in named_segments(segmentation).items():
            image = segmentation.GetSegmentation().GetSegment(sid).GetRepresentation("Binary labelmap")
            if image is None or image.GetNumberOfPoints() == 0:
                continue
            actual = vtk.vtkMatrix4x4()
            image.GetImageToWorldMatrix(actual)
            if not np.allclose(matrix_array(actual), expected, atol=1e-6, rtol=1e-6):
                raise ValueError("分段几何与 DCM 不一致：" + name)
            extent = image.GetExtent()
            for axis, dimension in enumerate(self.shape[::-1]):
                if extent[2*axis] < 0 or extent[2*axis+1] >= dimension:
                    raise ValueError("分段范围超出 DCM：" + name)

    def array(self, name, node=None):
        node = node or self.work
        segment = node.GetSegmentation().GetSegment(named_segments(node)[name])
        image = segment.GetRepresentation("Binary labelmap")
        result = np.zeros(self.shape, dtype=np.uint8)
        if image is not None and image.GetNumberOfPoints():
            x0, x1, y0, y1, z0, z1 = image.GetExtent()
            if x0 < 0 or y0 < 0 or z0 < 0 or x1 >= self.shape[2] or y1 >= self.shape[1] or z1 >= self.shape[0]:
                raise ValueError("分段超出参考图像范围：" + name)
            native = vtk_to_numpy(image.GetPointData().GetScalars()).reshape(image.GetDimensions()[::-1])
            result[z0:z1+1, y0:y1+1, x0:x1+1] = native == segment.GetLabelValue()
        return result

    def view_matrix(self):
        matrix = vtk.vtkMatrix4x4()
        self.volume.GetIJKToRASMatrix(matrix)
        if self.view_transform:
            transform = vtk.vtkMatrix4x4()
            self.view_transform.GetMatrixTransformToParent(transform)
            vtk.vtkMatrix4x4.Multiply4x4(transform,matrix,matrix)
        return matrix

    def set_view_geometry(self, equal=True, ratio=1.0, spacing=None, preset=False):
        """Change display geometry only, in the volume's own axes about its center."""
        if self.volume is None:
            raise RuntimeError("请先加载图像")
        if preset:
            spacing, equal = CORRECT_SPACING,False
        ratio = float(ratio)
        if not np.isfinite(ratio) or not 0.01 <= ratio <= 100:
            raise ValueError("帧轴比例必须在 0.01–100 之间")
        matrix = vtk.vtkMatrix4x4()
        self.volume.GetIJKToRASMatrix(matrix)
        original = matrix_array(matrix)
        original_spacing = np.linalg.norm(original[:3,:3],axis=0)
        if np.any(original_spacing <= 0):
            raise ValueError("图像间距无效")
        custom = None
        if spacing is not None:
            custom = np.asarray(spacing,dtype=float)
            if custom.shape != (3,) or not np.isfinite(custom).all() or np.any(custom < 1e-8) or np.any(custom > 10000):
                raise ValueError("X/Y/Z 间距须为 0.00000001–10000 范围内的有限正数")
        target = custom if custom is not None else (original_spacing[0]*np.array([1,1,ratio]) if equal else original_spacing)
        scale = target/original_spacing
        center = (np.array(self.shape[::-1])-1)/2
        local = np.diag([*scale,1.0])
        local[:3,3] = center*(1-scale)
        display = original @ local @ np.linalg.inv(original)
        if self.view_transform is None:
            self.view_transform = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLLinearTransformNode','SonoContour 显示间距')
            self.view_transform.SetAttribute('SonoContour.DisplayOnly','1')
            self.view_transform.SetSaveWithScene(False)
            self.view_transform.SetHideFromEditors(True)
            self.volume.SetAndObserveTransformNodeID(self.view_transform.GetID())
            if self.doctor:
                self.doctor.SetAndObserveTransformNodeID(self.view_transform.GetID())
            if self.work:
                self.work.SetAndObserveTransformNodeID(self.view_transform.GetID())
        transform = vtk.vtkMatrix4x4()
        for i in range(4):
            for j in range(4):
                transform.SetElement(i,j,float(display[i,j]))
        self.view_transform.SetMatrixTransformToParent(transform)
        self.view_preset = bool(preset)
        self.view_equal, self.view_ratio = bool(equal) and custom is None,ratio
        self.view_spacing = tuple(custom) if custom is not None else None
        if self.view_custom_spacing is None:
            self.view_custom_spacing = tuple(original_spacing)
        if custom is not None:
            self.view_custom_spacing = tuple(custom)

    def load_view(self, image_path, segmentation_path=None):
        """Load display-only nodes; never create a work file or editor state."""
        if self.case:
            raise RuntimeError("请先关闭当前病例")
        self.read_only = True
        try:
            image_path = Path(image_path).expanduser()
            if not image_path.is_file():
                raise ValueError("图像文件不存在")
            if segmentation_path and not Path(segmentation_path).is_file():
                raise ValueError("分割文件不存在")
            self.case = SimpleNamespace(uid=image_path.name, ranges=[], annotation_exempt=False)
            self.volume = slicer.util.loadVolume(str(image_path), {"show": False})
            if segmentation_path:
                self.doctor = slicer.util.loadSegmentation(str(segmentation_path), {"show": False})
                if self.doctor is None:
                    raise ValueError("分割读取失败")
            self._prepare_view()
        except Exception:
            self.close()
            raise

    def _prepare_view(self):
        image = self.volume.GetImageData() if self.volume else None
        if image is None or image.GetNumberOfScalarComponents() != 1:
            raise ValueError("只读查看仅支持单通道多帧图像")
        self.shape = tuple(image.GetDimensions()[::-1])
        if min(self.shape) < 1:
            raise ValueError("图像没有有效帧")
        self.volume.SetSaveWithScene(False)
        if self.doctor is not None:
            self.doctor.SetSaveWithScene(False)
            if not self.doctor.CreateBinaryLabelmapRepresentation():
                raise ValueError("分割无法转换为二维标签图")
            self.validate_geometry(self.doctor)
            occupied = set()
            for sid in named_segments(self.doctor).values():
                segment = self.doctor.GetSegmentation().GetSegment(sid)
                labelmap = segment.GetRepresentation("Binary labelmap")
                if labelmap is not None and labelmap.GetNumberOfPoints():
                    native = vtk_to_numpy(labelmap.GetPointData().GetScalars()).reshape(labelmap.GetDimensions()[::-1])
                    frames = np.flatnonzero(np.any(native == segment.GetLabelValue(), axis=(1,2)))
                    occupied.update(int(k)+labelmap.GetExtent()[4] for k in frames)
            self.doctor_frames = np.array(sorted(occupied),dtype=int)
        self.set_view_geometry(preset=True)

    def load_view_nodes(self, volume, segmentation=None):
        """Snapshot unsaved scene data without mutating or owning the sources."""
        if self.case:
            raise RuntimeError("请先关闭当前病例")
        self.read_only = True
        try:
            if volume is None or not volume.IsA('vtkMRMLScalarVolumeNode') or volume.GetScene() != slicer.mrmlScene:
                raise ValueError("请选择当前场景中的单通道图像")
            if volume.GetImageData() is None:
                raise ValueError("所选图像没有像素数据")
            if segmentation is not None and (not segmentation.IsA('vtkMRMLSegmentationNode') or segmentation.GetScene() != slicer.mrmlScene):
                raise ValueError("请选择当前场景中的分割")
            self.case = SimpleNamespace(uid=volume.GetName(),ranges=[],annotation_exempt=False)
            self.volume = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLScalarVolumeNode',volume.GetName()+' 只读副本')
            self.volume.CopyOrientation(volume)
            image = vtk.vtkImageData()
            image.DeepCopy(volume.GetImageData())
            self.volume.SetAndObserveImageData(image)
            self.volume.CreateDefaultDisplayNodes()
            if volume.GetDisplayNode():
                self.volume.GetDisplayNode().CopyContent(volume.GetDisplayNode())
            self._copy_scene_geometry(volume,self.volume)
            if segmentation is not None:
                self.doctor = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLSegmentationNode',segmentation.GetName()+' 只读副本')
                self.doctor.GetSegmentation().DeepCopy(segmentation.GetSegmentation())
                self.doctor.CreateDefaultDisplayNodes()
                self.doctor.GetDisplayNode().SetVisibility(False)
                self._copy_scene_geometry(segmentation,self.doctor)
            self._prepare_view()
        except Exception:
            self.close()
            raise

    @staticmethod
    def _copy_scene_geometry(source, target):
        parent = source.GetParentTransformNode()
        if parent is None or parent.GetAttribute('SonoContour.DisplayOnly') == '1':
            return
        matrix = vtk.vtkMatrix4x4()
        if not parent.GetMatrixTransformToWorld(matrix):
            raise ValueError("暂不支持带非线性变换的场景数据")
        temporary = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLLinearTransformNode')
        try:
            temporary.SetMatrixTransformToParent(matrix)
            target.SetAndObserveTransformNodeID(temporary.GetID())
            if not slicer.vtkSlicerTransformLogic().hardenTransform(target):
                raise ValueError("无法读取所选数据的空间变换")
        finally:
            remove_node(temporary)

    def load_standalone(self, image_path, segmentation_path=None):
        """Edit an independent copy; defer output selection and disk writes."""
        self.load_view(image_path,segmentation_path)
        try:
            self.standalone = True
            self.read_only = False
            self.case = SimpleNamespace(uid=Path(image_path).name,ranges=[],annotation_exempt=False,
                output=None,image=Path(image_path).resolve(),
                doctor=Path(segmentation_path).resolve() if segmentation_path else None,
                warnings=[],note='',review_category='')
            self.work = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLSegmentationNode','独立工作分割')
            self.work.SetSaveWithScene(False)
            self.work.CreateDefaultDisplayNodes()
            if self.doctor is not None:
                self.work.GetSegmentation().DeepCopy(self.doctor.GetSegmentation())
            if not named_segments(self.work):
                self.work.GetSegmentation().AddEmptySegment('','Segment_1',(0.5,0.7,0.5))
            self.work.SetAndObserveTransformNodeID(self.view_transform.GetID())
            self.work.SetReferenceImageGeometryParameterFromVolumeNode(self.volume)
            self._enable_work_editor()
            self.work.GetDisplayNode().SetVisibility(False)
            # An unsaved imported work copy must participate in switch/close prompts.
            self.dirty = True
        except Exception:
            self.close()
            raise

    def load(self, case):
        if self.case:
            raise RuntimeError("请先关闭当前病例")
        self.case = case
        self.safety_error = None
        try:
            self.volume = slicer.util.loadVolume(str(case.image), {"name": case.uid + " 图像"})
            if not self.volume or self.volume.GetImageData().GetNumberOfScalarComponents() != 1:
                raise ValueError("第一版仅支持单通道多帧超声 DCM")
            self.shape = slicer.util.arrayFromVolume(self.volume).shape
            if len(self.shape) != 3:
                raise ValueError("DCM 未读取为三维帧堆栈")
            case.ranges, warnings = ([], []) if case.annotation_exempt else parse_ranges(case.note, self.shape[0], case.review_category)
            case.warnings = list(dict.fromkeys(case.warnings + warnings))
            self.doctor = doctor = slicer.util.loadSegmentation(str(case.doctor))
            if not doctor:
                raise ValueError("医生标注读取失败")
            self.validate_geometry(doctor)
            doctors = named_segments(doctor)
            if not doctors:
                raise ValueError("医生标注中没有分段")
            present = np.zeros(self.shape[0], dtype=bool)
            for sid in doctors.values():
                segment = doctor.GetSegmentation().GetSegment(sid)
                image = segment.GetRepresentation("Binary labelmap")
                if image is not None and image.GetNumberOfPoints():
                    native = vtk_to_numpy(image.GetPointData().GetScalars()).reshape(image.GetDimensions()[::-1])
                    frames = np.flatnonzero(np.any(native == segment.GetLabelValue(), axis=(1, 2)))
                    present[frames + image.GetExtent()[4]] = True
            self.doctor_frames = np.flatnonzero(present)
            doctor.SetName(case.uid + " 医生参考（不编辑）")
            doctor.SetSaveWithScene(False)
            self._doctor_visible = True
            self.set_doctor_visibility(True)
            if case.output.exists():
                self.work = slicer.util.loadSegmentation(str(case.output))
                if not self.work:
                    raise ValueError("工作标注读取失败")
                self.validate_geometry(self.work)
            else:
                self.work = slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSegmentationNode")
                self.work.CreateDefaultDisplayNodes()
                # Copy names/colors only. Doctor pixels stay solely in the reference node.
                for sid in doctors.values():
                    source = doctor.GetSegmentation().GetSegment(sid)
                    self.work.GetSegmentation().AddEmptySegment("", source.GetName(), source.GetColor())
            if not named_segments(self.work):
                raise ValueError("工作标注中没有分段")
            self.work.SetName(case.uid + " 我的轮廓")
            self.work.AddDefaultStorageNode()
            self.work.GetStorageNode().SetFileName(str(case.output))
            self.work.SetReferenceImageGeometryParameterFromVolumeNode(self.volume)
            self.set_view_geometry(preset=True)
            self._enable_work_editor(persist_empty=not case.output.exists())
        except Exception:
            self.close()
            raise

    def _enable_work_editor(self, persist_empty=False):
        """Bind common editable lifecycle after a work segmentation is prepared."""
        self.editor_node = slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSegmentEditorNode", "乳腺轮廓编辑参数")
        self._configure_mask()
        if persist_empty:
            # Persist the empty work file immediately; no contour check is
            # needed before the first stroke. Use the normal verified writer.
            self.save()
        self.dirty = False
        segmentation = self.work.GetSegmentation()
        for event in (slicer.vtkSegmentation.SegmentModified, slicer.vtkSegmentation.SegmentAdded,
                      slicer.vtkSegmentation.SegmentRemoved, slicer.vtkSegmentation.SourceRepresentationModified):
            self._observers.append((segmentation, segmentation.AddObserver(event, self._on_modified)))
        self._observers.append((self.editor_node, self.editor_node.AddObserver(vtk.vtkCommand.ModifiedEvent, self._on_parameters)))
        display = self.work.GetDisplayNode()
        display.SetVisibility2DFill(True)
        display.SetOpacity2DFill(0.8)
        display.SetVisibility2DOutline(False)
        display.SetVisibility3D(False)

    def _configure_mask(self):
        if not self.editor_node:
            return
        old = self.editor_node.StartModify()
        self.editor_node.SetMaskMode(slicer.vtkMRMLSegmentationNode.EditAllowedEverywhere)
        self.editor_node.SetMaskSegmentID("")
        self.editor_node.SetOverwriteMode(slicer.vtkMRMLSegmentEditorNode.OverwriteNone)
        self.editor_node.SetSourceVolumeIntensityMask(False)
        self.editor_node.EndModify(old)

    def set_doctor_visibility(self, visible):
        """Restore the entire reference display chain, without touching pixels."""
        self._doctor_visible = bool(visible)
        if self.doctor and self.doctor is not self._doctor_observed_node:
            self._doctor_observed_node = self.doctor
            self._observers.append((self.doctor, self.doctor.AddObserver(
                slicer.vtkMRMLDisplayableNode.DisplayModifiedEvent, self._on_doctor_display_modified)))
        self._restore_doctor_display()

    def _on_doctor_display_modified(self, caller=None, event=None):
        if self.protect_doctor_display and not self._doctor_display_busy and not self._doctor_display_pending:
            # Repair after the native visibility transaction finishes. Reentrant
            # setters can leave renderer caches hidden even if MRML says visible.
            self._doctor_display_pending = True
            qt.QTimer.singleShot(0, self._finish_doctor_display)

    def _finish_doctor_display(self):
        self._doctor_display_pending = False
        if self.protect_doctor_display:
            self._restore_doctor_display(force_refresh=True)

    def set_readonly_opacity(self, value):
        if not self.read_only:
            return
        self.readonly_opacity = min(1.0,max(0.0,float(value)))
        self._restore_doctor_display()

    def set_temporary_fill(self, enabled):
        if not self.read_only or self.doctor is None:
            raise RuntimeError("临时填充仅用于含分割的只读查看")
        if not enabled:
            remove_node(self.fill_preview)
            self.fill_preview = None
            self._restore_doctor_display()
            return
        if self.fill_preview is not None:
            return
        preview = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLSegmentationNode','临时轮廓填充（不保存）')
        try:
            preview.SetSaveWithScene(False)
            preview.SetHideFromEditors(True)
            preview.GetSegmentation().DeepCopy(self.doctor.GetSegmentation())
            preview.SetAndObserveTransformNodeID(self.doctor.GetTransformNodeID())
            for sid in named_segments(self.doctor).values():
                source = self.doctor.GetSegmentation().GetSegment(sid)
                labelmap = source.GetRepresentation('Binary labelmap')
                if labelmap is None or not labelmap.GetNumberOfPoints():
                    continue
                native = vtk_to_numpy(labelmap.GetPointData().GetScalars()).reshape(labelmap.GetDimensions()[::-1])
                mask = np.asarray(native == source.GetLabelValue(),dtype=np.uint8)
                # Fill only enclosed 2D holes in each original K frame. Never
                # bridge open contours or connect shapes across adjacent frames.
                for frame in range(mask.shape[0]):
                    if mask[frame].any():
                        mask[frame] = ndi.binary_fill_holes(mask[frame])
                image = slicer.vtkOrientedImageData()
                image.DeepCopy(labelmap)
                image.GetPointData().SetScalars(numpy_to_vtk(mask.ravel(),deep=True,array_type=vtk.VTK_UNSIGNED_CHAR))
                target = preview.GetSegmentation().GetSegment(sid)
                target.SetLabelValue(1)
                target.RemoveRepresentation('Closed surface')
                target.AddRepresentation('Binary labelmap',image)
            preview.CreateDefaultDisplayNodes()
            self.fill_preview = preview
            self._restore_doctor_display()
        except Exception:
            self.fill_preview = None
            remove_node(preview)
            self._restore_doctor_display()
            raise

    def _restore_doctor_display(self, force_refresh=False):
        if self._doctor_display_busy or not self.doctor or not self.doctor.GetScene():
            return
        self._doctor_display_busy = True
        try:
            for node,visible in ((self.doctor,self._doctor_visible and self.fill_preview is None),
                                 (self.fill_preview,self._doctor_visible)):
                if node is None or not node.GetScene():
                    continue
                node.CreateDefaultDisplayNodes()
                display = node.GetDisplayNode()
                old = display.StartModify()
                try:
                    display.SetVisibility(visible)
                    if not visible:
                        continue
                    # The global eye alone cannot undo hidden segments, zero
                    # opacity, 2D visibility or a restriction to another slice view.
                    display.SetVisibility2D(True)
                    display.SetOpacity(1.0)
                    display.SetVisibility2DFill(True)
                    display.SetOpacity2DFill(self.readonly_opacity if self.read_only else 0.35)
                    display.SetVisibility2DOutline(False)
                    display.SetVisibility3D(False)
                    display.SetPreferredDisplayRepresentationName2D("Binary labelmap")
                    if display.GetNumberOfViewNodeIDs():
                        display.RemoveAllViewNodeIDs()
                    segmentation = node.GetSegmentation()
                    for index in range(segmentation.GetNumberOfSegments()):
                        sid = segmentation.GetNthSegmentID(index)
                        if not display.GetSegmentVisibility(sid):
                            display.SetSegmentVisibility(sid, True)
                        if not display.GetSegmentVisibility2DFill(sid):
                            display.SetSegmentVisibility2DFill(sid, True)
                        if display.GetSegmentOpacity2DFill(sid) != 1.0:
                            display.SetSegmentOpacity2DFill(sid, 1.0)
                finally:
                    display.EndModify(old)
                if force_refresh:
                    display.Modified()
        finally:
            self._doctor_display_busy = False

    def _on_parameters(self, caller=None, event=None):
        if self._busy:
            return
        self._busy = True
        try:
            self._configure_mask()
        finally:
            self._busy = False

    def _on_modified(self, caller=None, event=None):
        if self._busy:
            return
        self.dirty = True
        # SegmentModified may be emitted halfway through a native import/undo.
        # Never mutate a segmentation reentrantly inside that transaction.
        if not self._guard_pending:
            self._guard_pending = True
            qt.QTimer.singleShot(0, self._finish_edit)

    def _finish_edit(self):
        self._guard_pending = False
        if self.work and self.changed and self.dirty:
            # Never export or scan labelmaps on the interactive paint/undo path.
            self.changed(False)

    def enforce(self):
        if self.read_only:
            raise RuntimeError("只读查看不允许编辑、检查或保存")
        for node in (self.volume,self.work,self.doctor):
            if node and node.GetParentTransformNode() is not self.view_transform:
                raise ValueError("病例上的空间变换被更改，请重新打开病例")
        if self.view_transform and self.view_transform.GetParentTransformNode():
            raise ValueError("显示变换的父变换被更改，请重新打开病例")
        self.validate_geometry(self.work)
        return False

    def check(self, progress=None):
        self.enforce()
        issues = []
        occupied = np.zeros(self.shape[0], dtype=bool)
        # Process one full segment at a time to bound memory use.
        for name in named_segments(self.work):
            a = self.array(name)
            occupied |= np.any(a, axis=(1, 2))
            issues.extend(check_arrays({name: a}, [], [], progress))
            del a
        from .core import Issue
        expected = {k for r in self.case.ranges for k in range(r.start, min(self.shape[0], r.end+1))}
        issues.extend(Issue(k, "", "待确认空帧", "表格范围内所有分段均为空", False)
                      for k in sorted(expected) if not occupied[k])
        return sorted(issues, key=lambda x: (x.frame, x.segment, x.kind))

    def save(self):
        if self.standalone and self.case.output is None:
            raise RuntimeError("请先选择工作分割输出文件")
        if self.standalone:
            output = Path(self.case.output).resolve()
            sources = [self.case.image,self.case.doctor]
            if any(source is not None and (output == source or (output.exists() and source.exists() and output.samefile(source))) for source in sources):
                raise ValueError("请另选输出文件，不能覆盖源图像或源分割")
        self.enforce()
        if self.safety_error:
            raise RuntimeError(self.safety_error)
        names = named_segments(self.work)
        signatures = {}
        for name, sid in names.items():
            segment = self.work.GetSegmentation().GetSegment(sid)
            a = self.array(name)
            signatures[name] = (sid, tuple(segment.GetColor()), hashlib.sha256(a).hexdigest())
            del a
        clone = slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSegmentationNode", "轮廓保存副本")
        clone.SetHideFromEditors(True)
        clone.GetSegmentation().DeepCopy(self.work.GetSegmentation())
        # The clone is saved without the display transform. Serialize the
        # original voxel geometry rather than the transformed world geometry.
        reference = slicer.vtkOrientedImageData()
        matrix = vtk.vtkMatrix4x4()
        self.volume.GetIJKToRASMatrix(matrix)
        reference.SetGeometryFromImageToWorldMatrix(matrix)
        reference.SetExtent(self.volume.GetImageData().GetExtent())
        clone.GetSegmentation().SetConversionParameter('Reference image geometry',
            slicer.vtkSegmentationConverter.SerializeImageGeometry(reference))
        try:
            def write(path):
                # AddDefaultStorageNode owns/releases the native factory reference.
                # Calling CreateDefaultStorageNode directly leaks that reference.
                clone.AddDefaultStorageNode()
                storage = clone.GetStorageNode()
                if storage is None:
                    raise IOError("无法创建 NRRD 存储节点")
                storage.SetFileName(str(path))
                storage.SetUseCompression(True)
                storage.SetCropToMinimumExtent(False)
                if not storage.WriteData(clone):
                    raise IOError("Slicer 写入 NRRD 失败")

            def validate(path):
                reopened = None
                try:
                    reopened = slicer.util.loadSegmentation(str(path))
                    if reopened is None:
                        raise IOError("无法重新读取临时结果")
                    self.validate_geometry(reopened)
                    loaded = named_segments(reopened, True)
                    if set(loaded) != set(names):
                        raise IOError("保存后分段列表不一致")
                    for name, sid in loaded.items():
                        segment = reopened.GetSegmentation().GetSegment(sid)
                        a = self.array(name, reopened)
                        original_id, color, digest = signatures[name]
                        if sid != original_id or not np.allclose(segment.GetColor(), color):
                            raise IOError("保存后分段属性不一致：" + name)
                        if hashlib.sha256(a).hexdigest() != digest:
                            raise IOError("保存后轮廓像素不一致：" + name)
                        del a
                finally:
                    remove_node(reopened)

            backup = atomic_save(self.case.output, write, validate)
            self.dirty = False
            return backup
        finally:
            remove_node(clone)
