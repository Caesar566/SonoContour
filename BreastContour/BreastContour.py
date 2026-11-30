"""Slicer scripted module: breast ultrasound contour annotation."""
from pathlib import Path
import logging
import os

import ctk
import qt
import slicer
import vtk
from slicer.ScriptedLoadableModule import ScriptedLoadableModule, ScriptedLoadableModuleWidget

from BreastContourLib.readonly_views import ReadOnlyViews, configure_slice, fit_slice
from BreastContourLib.core import discover_cases
from BreastContourLib.runtime import CaseSession, named_segments, annotation_status, saved_annotation_status


class BreastContour(ScriptedLoadableModule):
    def __init__(self, parent):
        super().__init__(parent)
        parent.title = "乳腺超声轮廓标注"
        parent.categories = ["Segmentation"]
        parent.dependencies = ["Segmentations", "SegmentEditor"]
        parent.contributors = ["BreastContour"]
        parent.helpText = "导入病例根目录，逐帧描绘轮廓。医生原始标注作为独立参考，所有工作帧可编辑；保存为当前病例的 Segment.nrrd。"
        parent.acknowledgementText = "Built with 3D Slicer."


class BreastContourWidget(ScriptedLoadableModuleWidget):
    def setup(self):
        super().setup()
        if not getattr(slicer.modules, "_breastContourSmartRegistered", False):
            import qSlicerSegmentationsEditorEffectsPythonQt as effects
            adapter = effects.qSlicerSegmentEditorScriptedEffect(None)
            # Slicer loads scripted effects under their parent directory name.
            # Keep effects outside BreastContourLib so its package is preserved.
            adapter.setPythonSource(str(Path(__file__).parent / "BreastContourEffects" / "SegmentEditorSmartContourEffect.py").replace("\\", "/"))
            adapter.self().register()
            slicer.modules._breastContourSmartRegistered = True
        self.session = CaseSession(self.on_data_changed)
        self.cases = []
        self._case_statuses = {}
        self.current_index = -1
        self.issues = []
        self._updating = False
        self._brush_busy = False
        self._loading = False
        self._fit_generation = 0
        self._annotation_side_views = []
        self._readonly_views = None
        self._slice_observer = None
        self._wheel_observers = []
        self._wheel_event_tags = {}
        self._brush_observer = None
        self._active = False
        self._frame = 0
        self._last_effect = None
        self._space_smart = False
        self._space_restore_effect = ""
        self.shortcuts = []

        data_group = ctk.ctkCollapsibleButton()
        data_group.text = "病例导入与切换"
        self.layout.addWidget(data_group)
        data_layout = qt.QVBoxLayout(data_group)
        self.root_path = ctk.ctkPathLineEdit()
        self.root_path.setSizePolicy(qt.QSizePolicy.Ignored, qt.QSizePolicy.Preferred)
        self.root_path.filters = ctk.ctkPathLineEdit.Dirs
        default_root = Path(__file__).resolve().parent.parent
        default_path = str(default_root) if (default_root / "segmentations.xlsx").exists() else ""
        self.root_path.currentPath = str(slicer.app.settings().value("BreastContour/Root", default_path))
        self._accepted_root_path = self.root_path.currentPath
        self._last_root_key = self.root_key(self.root_path.currentPath)
        self._importing_root = False
        self._auto_import_timer = qt.QTimer(self.root_path)
        self._auto_import_timer.setSingleShot(True)
        self._auto_import_timer.setInterval(350)
        self._auto_import_timer.connect("timeout()", self.auto_import_root)
        data_layout.addWidget(self.root_path)
        self.import_button = qt.QPushButton("导入根目录")
        data_layout.addWidget(self.import_button)
        self.view_button = qt.QPushButton("单独导入图像和分割（可编辑）")
        self.view_button.connect("clicked()", self.choose_view_files)
        data_layout.addWidget(self.view_button)
        self.scene_view_button = qt.QPushButton('导入当前场景图像和分割（只读）')
        self.scene_view_button.connect('clicked()',self.choose_scene_view)
        data_layout.addWidget(self.scene_view_button)
        self.case_combo = qt.QComboBox()
        self.case_combo.minimumContentsLength = 20
        self.case_combo.sizeAdjustPolicy = qt.QComboBox.AdjustToMinimumContentsLengthWithIcon
        data_layout.addWidget(self.case_combo)
        case_buttons = qt.QHBoxLayout()
        self.previous_case = qt.QPushButton("上一例")
        self.next_case = qt.QPushButton("下一例")
        case_buttons.addWidget(self.previous_case)
        case_buttons.addWidget(self.next_case)
        data_layout.addLayout(case_buttons)
        self.note_label = qt.QLabel("请选择含 segmentations.xlsx 的病例根目录。")
        self.note_label.wordWrap = True
        self.note_label.textFormat = qt.Qt.PlainText
        self.note_label.setTextInteractionFlags(qt.Qt.TextSelectableByMouse)
        data_layout.addWidget(self.note_label)

        self.annotation_panel = qt.QWidget()
        self.layout.addWidget(self.annotation_panel)
        panel_layout = qt.QVBoxLayout(self.annotation_panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        self.frame_label = qt.QLabel("尚未加载病例")
        self.frame_label.wordWrap = True
        self.frame_label.textFormat = qt.Qt.PlainText
        panel_layout.addWidget(self.frame_label)
        frame_row = qt.QHBoxLayout()
        self.previous_frame = qt.QPushButton("←")
        self.next_frame = qt.QPushButton("→")
        self.frame_spin = qt.QSpinBox()
        self.frame_spin.setPrefix("帧索引 ")
        frame_row.addWidget(self.previous_frame)
        frame_row.addWidget(self.frame_spin)
        frame_row.addWidget(self.next_frame)
        panel_layout.addLayout(frame_row)
        self.frame_slider = qt.QSlider(qt.Qt.Horizontal)
        panel_layout.addWidget(self.frame_slider)
        self.jump_combo = qt.QComboBox()
        self.jump_combo.minimumContentsLength = 20
        self.jump_combo.sizeAdjustPolicy = qt.QComboBox.AdjustToMinimumContentsLengthWithIcon
        self.jump_combo.addItem("跳转范围端点或医生帧…", -1)
        panel_layout.addWidget(self.jump_combo)

        self.view_options = qt.QWidget()
        view_form = qt.QFormLayout(self.view_options)
        view_form.setContentsMargins(0,0,0,0)
        self.view_direction = qt.QComboBox()
        self.view_direction.addItems(['K / 原始帧（红）','I / Sagittal（黄）','J / Coronal（绿）'])
        self.view_direction.minimumContentsLength = 12
        self.view_direction.sizeAdjustPolicy = qt.QComboBox.AdjustToMinimumContentsLengthWithIcon
        self.view_direction.connect('currentIndexChanged(int)',self.view_direction_changed)
        view_form.addRow('当前切片视图',self.view_direction)
        self.view_aspect = qt.QComboBox()
        self.view_aspect.minimumContentsLength = 12
        self.view_aspect.sizeAdjustPolicy = qt.QComboBox.AdjustToMinimumContentsLengthWithIcon
        self.view_aspect.addItems(['正确距离（0.11 / 0.11 / 0.33 mm）','原始比例','自定义间距','等体素显示'])
        self.view_aspect.connect('currentIndexChanged(int)',self.view_geometry_changed)
        view_form.addRow('查看比例',self.view_aspect)
        self.view_ratio = qt.QDoubleSpinBox()
        self.view_ratio.setRange(0.01,100)
        self.view_ratio.setDecimals(4)
        self.view_ratio.setSingleStep(0.1)
        self.view_ratio.setValue(1)
        self.view_ratio.connect('valueChanged(double)',self.view_geometry_changed)
        view_form.addRow('帧轴比例',self.view_ratio)
        self.view_spacing_inputs = []
        for axis in ('X / I','Y / J','Z / K'):
            spacing_input = qt.QDoubleSpinBox()
            spacing_input.setSizePolicy(qt.QSizePolicy.Ignored,qt.QSizePolicy.Fixed)
            spacing_input.setDecimals(8)
            spacing_input.setRange(0.00000001,10000)
            spacing_input.setSingleStep(0.001)
            spacing_input.setSuffix(' mm')
            spacing_input.setKeyboardTracking(False)
            view_form.addRow(axis+' 显示间距',spacing_input)
            self.view_spacing_inputs.append(spacing_input)
        self.apply_spacing_button = qt.QPushButton('应用自定义间距')
        self.apply_spacing_button.connect('clicked()',self.view_geometry_changed)
        view_form.addRow(self.apply_spacing_button)
        warning = qt.QLabel('默认间距 X/Y/Z = 0.11 / 0.11 / 0.33 mm。原生切片条单位为 mm，索引为整数；原始文件不改写。')
        warning.wordWrap = True
        warning.setSizePolicy(qt.QSizePolicy.Ignored,qt.QSizePolicy.Preferred)
        view_form.addRow(warning)
        self.view_options.visible = False
        self.frame_spin.setSizePolicy(qt.QSizePolicy.Ignored,qt.QSizePolicy.Fixed)

        brush_row = qt.QFormLayout()
        self.paint_size = qt.QDoubleSpinBox()
        self.erase_size = qt.QDoubleSpinBox()
        for widget, effect, default in ((self.paint_size, "Paint", 1.5), (self.erase_size, "Erase", 15)):
            widget.setRange(0.5, 200)
            widget.setDecimals(1)
            widget.setSingleStep(0.1)
            widget.setSuffix(" 像素")
            widget.setValue(float(slicer.app.settings().value("BreastContour/" + effect + "Pixels", default)))
        brush_row.addRow("画笔直径", self.paint_size)
        brush_row.addRow("橡皮直径", self.erase_size)
        self.smart_tolerance = qt.QSpinBox()
        self.smart_tolerance.setRange(1, 100)
        self.smart_tolerance.setValue(int(slicer.app.settings().value("BreastContour/SmartTolerance", 15)))
        self.smart_tolerance.setToolTip("图像中按住空格临时启用智能标注，松开恢复原工具；滚轮调节边界阈值；左键确认；Esc 清除预览")
        self.smart_tolerance.connect("valueChanged(int)", self.smart_tolerance_changed)
        brush_row.addRow("智能轮廓边界容忍度", self.smart_tolerance)
        self.smart_radius = qt.QSpinBox()
        self.smart_radius.setRange(0, 50)
        self.smart_radius.setSuffix(" 像素")
        self.smart_radius.setValue(int(slicer.app.settings().value("BreastContour/SmartRadius", 6)))
        self.smart_radius.setToolTip("参考区域半径：0 为鼠标单像素；6 为 13×13 像素；使用区域偏暗灰度统计，不改变边界容忍度")
        self.smart_radius.connect("valueChanged(int)", self.smart_radius_changed)
        brush_row.addRow("智能轮廓参考区域半径", self.smart_radius)
        panel_layout.addLayout(brush_row)
        self.doctor_visible = qt.QCheckBox("显示医生原始轮廓（半透明参考）")
        self.doctor_visible.setChecked(True)
        self.doctor_visible.connect("toggled(bool)", self.set_doctor_visible)
        panel_layout.addWidget(self.doctor_visible)

        self.readonly_display_controls = qt.QWidget()
        display_layout = qt.QVBoxLayout(self.readonly_display_controls)
        display_layout.setContentsMargins(0,0,0,0)
        self.readonly_opacity_label = qt.QLabel('分割不透明度：35%')
        display_layout.addWidget(self.readonly_opacity_label)
        self.readonly_opacity_slider = qt.QSlider(qt.Qt.Horizontal)
        self.readonly_opacity_slider.setRange(0,100)
        self.readonly_opacity_slider.setValue(35)
        self.readonly_opacity_slider.setToolTip('0% 完全透明，100% 完全不透明；临时填充也使用此设置。')
        self.readonly_opacity_slider.connect('valueChanged(int)',self.readonly_opacity_changed)
        display_layout.addWidget(self.readonly_opacity_slider)
        self.temporary_fill_button = qt.QPushButton('临时填充轮廓（不保存）')
        self.temporary_fill_button.setCheckable(True)
        self.temporary_fill_button.connect('toggled(bool)',self.temporary_fill_changed)
        display_layout.addWidget(self.temporary_fill_button)
        self.readonly_display_controls.visible = False
        panel_layout.addWidget(self.readonly_display_controls)

        self.editor = slicer.qMRMLSegmentEditorWidget()
        self.empty_editor_node = slicer.vtkMRMLSegmentEditorNode()
        self.editor.setMRMLSegmentEditorNode(self.empty_editor_node)
        self.editor.setMRMLScene(slicer.mrmlScene)
        self.editor.setEffectNameOrder(["Paint", "Erase", "SmartContour"])
        self.editor.unorderedEffectsVisible = False
        self.editor.setSegmentationNodeSelectorVisible(False)
        self.editor.setSourceVolumeNodeSelectorVisible(False)
        self.editor.setAddRemoveSegmentButtonsVisible(False)
        self.editor.setSwitchToSegmentationsButtonVisible(False)
        self.editor.setSpecifyGeometryButtonVisible(False)
        self.editor.setShow3DButtonVisible(False)
        self.editor.setMaskingSectionVisible(False)
        self.editor.setJumpToSelectedSegmentEnabled(False)
        self.editor.setMaximumNumberOfUndoStates(5)
        self.editor.setUndoEnabled(True)

        save_row = qt.QHBoxLayout()
        self.check_button = qt.QPushButton("检查轮廓")
        self.save_button = qt.QPushButton("一键保存 (Ctrl+S)")
        save_row.addWidget(self.check_button)
        save_row.addWidget(self.save_button)
        panel_layout.addLayout(save_row)
        self.status = qt.QLabel("")
        self.status.wordWrap = True
        self.status.textFormat = qt.Qt.PlainText
        panel_layout.addWidget(self.status)
        panel_layout.addWidget(self.editor)
        panel_layout.addWidget(self.view_options)
        self.issue_list = qt.QListWidget()
        self.issue_list.minimumHeight = 160
        panel_layout.addWidget(self.issue_list)
        self.layout.addStretch(1)
        self.annotation_panel.enabled = False
        # Text should adapt to the panel, not force the image view narrower.
        for label in (self.note_label, self.frame_label, self.status):
            label.setMinimumWidth(0)
            label.setSizePolicy(qt.QSizePolicy.Ignored, qt.QSizePolicy.Preferred)

        self.import_button.connect("clicked()", self.import_root)
        # Connect only after restoring settings: startup remains manual.
        self.root_path.connect("currentPathChanged(QString)", self.root_path_changed)
        self.case_combo.connect("currentIndexChanged(int)", self.select_case)
        self.previous_case.connect("clicked()", lambda: self.select_case(self.current_index-1))
        self.next_case.connect("clicked()", lambda: self.select_case(self.current_index+1))
        self.previous_frame.connect("clicked()", lambda: self.go_to_frame(self._frame-1))
        self.next_frame.connect("clicked()", lambda: self.go_to_frame(self._frame+1))
        self.frame_spin.connect("valueChanged(int)", self.go_to_frame)
        self.frame_slider.connect("valueChanged(int)", self.go_to_frame)
        self.jump_combo.connect("activated(int)", self.jump_selected)
        self.paint_size.connect("valueChanged(double)", lambda value: self.size_changed("Paint", value))
        self.erase_size.connect("valueChanged(double)", lambda value: self.size_changed("Erase", value))
        self.check_button.connect("clicked()", self.run_check)
        self.save_button.connect("clicked()", self.save)
        self.issue_list.connect("currentRowChanged(int)", self.issue_selected)
        self._scene_observer = slicer.mrmlScene.AddObserver(slicer.vtkMRMLScene.StartCloseEvent, self.on_scene_close)
        window = slicer.util.mainWindow()
        if window:
            # WidgetWithChildrenShortcut keeps the standard Slicer save action usable
            # in other modules, while the application event filter routes Ctrl+S here.
            self.save_filter = SaveKeyFilter(self)
            slicer.app.installEventFilter(self.save_filter)

    def enter(self):
        self._active = True
        self.session.protect_doctor_display = True
        if not self.session.read_only:
            self.editor.setupViewObservations()
        if self.session.case:
            self.attach_view()
            if not self.session.read_only:
                self.editor.setActiveEffectByName("Paint")

    def exit(self):
        self._fit_generation += 1
        self.close_readonly_views()
        self._auto_import_timer.stop()
        self.end_space_smart()
        self._active = False
        self.session.protect_doctor_display = False
        self.editor.setActiveEffectByName("")
        self.editor.removeViewObservations()
        self.clear_overlay()
        if hasattr(self, "slice_widget"):
            self.slice_widget.sliceController().setVisible(True)

    def cleanup(self):
        self._auto_import_timer.stop()
        self._auto_import_timer.disconnect("timeout()", self.auto_import_root)
        self.root_path.disconnect("currentPathChanged(QString)", self.root_path_changed)
        self.detach()
        self.session.close()
        slicer.mrmlScene.RemoveObserver(self._scene_observer)
        if hasattr(self, "save_filter"):
            slicer.app.removeEventFilter(self.save_filter)

    def error(self, message):
        logging.error(message)
        slicer.util.errorDisplay(str(message), windowTitle="乳腺轮廓标注")

    def confirm_switch(self):
        if not self.session.case or not self.session.dirty:
            return True
        box = qt.QMessageBox(slicer.util.mainWindow())
        box.setWindowTitle("当前病例有未保存修改")
        box.setText("切换前如何处理当前标注？")
        save = box.addButton("保存并切换", qt.QMessageBox.AcceptRole)
        discard = box.addButton("放弃修改", qt.QMessageBox.DestructiveRole)
        box.addButton("取消", qt.QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() == save:
            return self.save()
        return box.clickedButton() == discard

    @staticmethod
    def root_key(path):
        return os.path.normcase(str(Path(path).expanduser().resolve())) if path else ""

    def root_path_changed(self, path):
        key = self.root_key(path)
        if key == self._last_root_key:
            return
        self._last_root_key = key
        self._auto_import_timer.start()

    def auto_import_root(self):
        path = self.root_path.currentPath
        if not path or not (Path(path).expanduser()/"segmentations.xlsx").is_file():
            return
        if not self.import_root() and self.session.case:
            # Cancellation must leave the path and loaded case consistent.
            old = self.root_path.blockSignals(True)
            self.root_path.currentPath = self._accepted_root_path
            self.root_path.blockSignals(old)
            self._last_root_key = self.root_key(self._accepted_root_path)

    def import_root(self):
        self._auto_import_timer.stop()
        if self._loading or self._importing_root:
            return False
        self._last_root_key = self.root_key(self.root_path.currentPath)
        self._importing_root = True
        self.import_button.enabled = False
        self.root_path.enabled = False
        try:
            cases = discover_cases(self.root_path.currentPath)
            if not cases:
                raise ValueError("没有找到病例")
            if not self.confirm_switch():
                return False
            self.detach()
            self.session.close()
            self.current_index = -1
            self.cases = cases
            self._case_statuses = {}
            self.case_combo.blockSignals(True)
            self.case_combo.clear()
            for case in cases:
                marker = "⚠ " if case.warnings else ""
                try:
                    self._case_statuses[case.uid] = saved_annotation_status(case)
                except Exception:
                    self._case_statuses[case.uid] = "待确认"
                    case.warnings.append("无法检查工作文件状态，请打开病例检查")
                    marker = "⚠ "
                resume = " [" + self._case_statuses[case.uid] + "]"
                self.case_combo.addItem(marker + case.uid + resume)
                self.case_combo.setItemData(self.case_combo.count-1, "\n".join(case.warnings), qt.Qt.ToolTipRole)
            self.case_combo.blockSignals(False)
            slicer.app.settings().setValue("BreastContour/Root", self.root_path.currentPath)
            self._accepted_root_path = self.root_path.currentPath
            self.select_case(0)
            return True
        except Exception as exc:
            self.error(exc)
            return False
        finally:
            self._importing_root = False
            self.import_button.enabled = True
            self.root_path.enabled = True

    def choose_view_files(self, editable=True):
        self._auto_import_timer.stop()
        dialog = qt.QDialog(slicer.util.mainWindow())
        dialog.setWindowTitle("单独导入图像和分割（可编辑）" if editable else "单独查看图像和分割（只读）")
        layout = qt.QFormLayout(dialog)
        image = ctk.ctkPathLineEdit()
        image.objectName = "readonlyImagePath"
        image.filters = ctk.ctkPathLineEdit.Files
        image.nameFilters = ["图像 (*.dcm *.nrrd *.nii *.nii.gz *.mha *.mhd)", "所有文件 (*)"]
        segmentation = ctk.ctkPathLineEdit()
        segmentation.objectName = "readonlySegmentationPath"
        segmentation.filters = ctk.ctkPathLineEdit.Files
        segmentation.nameFilters = ["分割 (*.nrrd *.seg.nrrd)", "所有文件 (*)"]
        layout.addRow("图像文件（必选）", image)
        layout.addRow("分割文件（可选）", segmentation)
        # Explicit widgets avoid PythonQt selecting the orientation-only
        # QDialogButtonBox overload and silently creating no standard buttons.
        buttons = qt.QHBoxLayout()
        load_button = qt.QPushButton("确认加载")
        load_button.objectName = "readonlyLoadButton"
        load_button.setDefault(True)
        cancel_button = qt.QPushButton("取消")
        load_button.connect("clicked()", dialog.accept)
        cancel_button.connect("clicked()", dialog.reject)
        requested_editable = [editable]
        if editable:
            preview_button = qt.QPushButton('仅预览（只读）')
            preview_button.objectName = 'standalonePreviewButton'
            def preview_only():
                requested_editable[0] = False
                dialog.accept()
            preview_button.connect('clicked()',preview_only)
            buttons.addWidget(preview_button)
        buttons.addStretch(1)
        buttons.addWidget(load_button)
        buttons.addWidget(cancel_button)
        layout.addRow(buttons)
        if dialog.exec() == qt.QDialog.Accepted:
            self.open_view(image.currentPath, segmentation.currentPath or None, editable=requested_editable[0])

    def choose_scene_view(self):
        self._auto_import_timer.stop()
        dialog = qt.QDialog(slicer.util.mainWindow())
        dialog.setWindowTitle('导入当前场景图像和分割（只读）')
        form = qt.QFormLayout(dialog)
        image = slicer.qMRMLNodeComboBox()
        image.objectName = 'readonlySceneImage'
        image.nodeTypes = ['vtkMRMLScalarVolumeNode']
        image.noneEnabled = True
        image.addEnabled = image.removeEnabled = image.renameEnabled = False
        image.setMRMLScene(slicer.mrmlScene)
        segmentation = slicer.qMRMLNodeComboBox()
        segmentation.objectName = 'readonlySceneSegmentation'
        segmentation.nodeTypes = ['vtkMRMLSegmentationNode']
        segmentation.noneEnabled = True
        segmentation.addEnabled = segmentation.removeEnabled = segmentation.renameEnabled = False
        segmentation.setMRMLScene(slicer.mrmlScene)
        volume = self.session.volume
        if volume is None:
            manager = slicer.app.layoutManager()
            view = manager.sliceWidget('Red') if manager else None
            if view:
                volume = view.sliceLogic().GetSliceCompositeNode().GetBackgroundVolumeID()
                volume = slicer.mrmlScene.GetNodeByID(volume) if volume else None
        if volume is None and image.nodeCount() == 1:
            volume = image.nodeFromIndex(0)
        image.setCurrentNode(volume)
        reference = self.session.work if self.session.work is not None else self.session.doctor
        if reference is None and segmentation.nodeCount() == 1:
            reference = segmentation.nodeFromIndex(0)
        segmentation.setCurrentNode(reference)
        form.addRow('当前图像（必选）',image)
        form.addRow('当前分割（可选）',segmentation)
        buttons = qt.QHBoxLayout()
        load = qt.QPushButton('确认加载')
        load.objectName = 'readonlySceneLoad'
        load.setDefault(True)
        load.enabled = image.currentNode() is not None
        image.connect('currentNodeChanged(vtkMRMLNode*)',lambda node:setattr(load,'enabled',node is not None))
        cancel = qt.QPushButton('取消')
        load.connect('clicked()',dialog.accept)
        cancel.connect('clicked()',dialog.reject)
        buttons.addWidget(load);buttons.addWidget(cancel)
        form.addRow(buttons)
        if dialog.exec() == qt.QDialog.Accepted:
            self.open_view(image.currentNode(),segmentation.currentNode())

    def set_view_mode_controls(self):
        readonly = self.session.read_only
        self.readonly_display_controls.visible = readonly
        self.readonly_display_controls.enabled = self.session.doctor is not None
        old = self.temporary_fill_button.blockSignals(True)
        self.temporary_fill_button.checked = self.session.fill_preview is not None
        self.temporary_fill_button.blockSignals(old)
        self.temporary_fill_button.text = '取消临时填充' if self.session.fill_preview is not None else '临时填充轮廓（不保存）'
        old = self.readonly_opacity_slider.blockSignals(True)
        self.readonly_opacity_slider.setValue(round(self.session.readonly_opacity*100))
        self.readonly_opacity_slider.blockSignals(old)
        self.readonly_opacity_label.text = f'分割不透明度：{self.readonly_opacity_slider.value}%'
        self.view_options.visible = True
        self.view_direction.visible = readonly
        self.view_options.layout().labelForField(self.view_direction).visible = readonly
        old = self.view_aspect.blockSignals(True)
        self.view_aspect.setCurrentIndex(0 if self.session.view_preset else (3 if self.session.view_equal else (2 if self.session.view_spacing is not None else 1)))
        self.view_aspect.blockSignals(old)
        old = self.view_ratio.blockSignals(True)
        self.view_ratio.setValue(self.session.view_ratio)
        self.view_ratio.blockSignals(old)
        self.view_ratio.enabled = self.session.view_equal
        for control,value in zip(self.view_spacing_inputs,self.session.view_custom_spacing):
            control.setValue(value)
            control.enabled = self.view_aspect.currentIndex == 2
        self.apply_spacing_button.enabled = self.view_aspect.currentIndex == 2
        if not readonly:
            self.frame_spin.setPrefix('帧索引 ')
            for control in (self.frame_spin,self.frame_slider,self.previous_frame,self.next_frame):
                control.enabled = True
        for control in (self.editor, self.paint_size, self.erase_size,
                        self.smart_tolerance, self.smart_radius, self.check_button,
                        self.save_button, self.issue_list):
            control.enabled = not readonly
        self.doctor_visible.text = "显示分割（只读）" if readonly else ("显示导入时的原始分割参考" if self.session.standalone else "显示医生原始轮廓（半透明参考）")
        self.doctor_visible.enabled = self.session.doctor is not None

    def view_direction_changed(self, index):
        if self._readonly_views and 0 <= index < 3:
            self._readonly_views.activate(ReadOnlyViews.NAMES[index])

    def view_geometry_changed(self, *args):
        self.view_ratio.enabled = self.view_aspect.currentIndex == 3
        custom = self.view_aspect.currentIndex == 2
        for control in self.view_spacing_inputs:
            control.enabled = custom
        self.apply_spacing_button.enabled = custom
        values = tuple(control.value for control in self.view_spacing_inputs) if custom else None
        arguments = (self.view_aspect.currentIndex == 3,self.view_ratio.value,values,self.view_aspect.currentIndex == 0)
        if self._readonly_views:
            self._readonly_views.apply_geometry(*arguments)
        elif self.session.volume and not self._loading:
            frame = self._frame
            self.end_space_smart()
            effect = self.editor.activeEffect()
            restore = effect.name if effect else ''
            self.editor.setActiveEffectByName('')
            try:
                self.session.set_view_geometry(*arguments)
                self.attach_view()
                self.go_to_frame(frame)
            finally:
                self.editor.setActiveEffectByName(restore)
                self.on_effect_changed()

    def close_readonly_views(self):
        if self._readonly_views:
            self._readonly_views.close()
            self._readonly_views = None

    def open_view(self, image_path, segmentation_path=None, editable=False):
        if self._loading or self._importing_root:
            return False
        self._auto_import_timer.stop()
        candidate = CaseSession(self.on_data_changed)
        self._loading = True
        slicer.app.setOverrideCursor(qt.Qt.WaitCursor)
        try:
            # Read and validate before detaching the current view or saving it.
            if hasattr(image_path,'IsA'):
                image_node, segmentation_node = image_path,segmentation_path
                candidate.load_view_nodes(image_node,segmentation_node)
                image_path = image_node.GetName()+'（当前场景）'
                segmentation_path = segmentation_node.GetName()+'（当前场景）' if segmentation_node else None
            elif editable:
                candidate.load_standalone(image_path,segmentation_path)
            else:
                candidate.load_view(image_path, segmentation_path)
            self._loading = False
            allowed = self.confirm_switch()
            self._loading = True
            if not allowed:
                candidate.close()
                return False
            old = self.session
            if old.case and not old.read_only:
                self.update_case_status(old.case,self._case_statuses.get(old.case.uid,"待确认"))
            old_index = self.current_index
            self.detach()
            self.session = candidate
            try:
                self.set_view_mode_controls()
                self.annotation_panel.enabled = True
                if not self.session.read_only:
                    self.editor.setMRMLSegmentEditorNode(self.session.editor_node)
                    self.editor.setSegmentationNode(self.session.work)
                    self.editor.setSourceVolumeNode(self.session.volume)
                    self.session.work.GetDisplayNode().SetVisibility(True)
                    self.editor.setCurrentSegmentID(next(iter(named_segments(self.session.work).values())))
                    self.editor.setupViewObservations()
                    self._brush_observer = self.session.editor_node.AddObserver(vtk.vtkCommand.ModifiedEvent,self.brush_parameters_changed,-1.0)
                self.frame_spin.setRange(0,self.session.shape[0]-1)
                self.frame_slider.setRange(0,self.session.shape[0]-1)
                self.attach_view()
            except Exception:
                self.detach()
                self.session = old
                self.current_index = old_index
                if old.case:
                    self.set_view_mode_controls()
                    self.frame_spin.setRange(0,old.shape[0]-1)
                    self.frame_slider.setRange(0,old.shape[0]-1)
                    if not old.read_only:
                        self.editor.setMRMLSegmentEditorNode(old.editor_node)
                        self.editor.setSegmentationNode(old.work)
                        self.editor.setSourceVolumeNode(old.volume)
                    self.attach_view()
                raise
            old.close()
            self.current_index = -1
            self.case_combo.blockSignals(True)
            self.case_combo.setCurrentIndex(-1)
            self.case_combo.blockSignals(False)
            self.issues = []
            self.issue_list.clear()
            self.jump_combo.clear()
            self.jump_combo.addItem("跳转分割非空帧…", -1)
            for frame in self.session.doctor_frames:
                self.jump_combo.addItem(f"分割帧：{int(frame)}",int(frame))
            metrics = qt.QFontMetrics(self.note_label.font)
            def short_name(path):
                return metrics.elidedText(Path(path).name,qt.Qt.ElideMiddle,260) if path else "未选择"
            mode = '独立标注 · 无表格，所有帧可编辑' if self.session.standalone else '只读查看 · 不使用表格'
            self.note_label.text = mode + "\n图像：" + short_name(image_path) + "\n分割：" + short_name(segmentation_path)
            self.note_label.toolTip = "图像：" + str(image_path) + "\n分割：" + (str(segmentation_path) if segmentation_path else "未选择")
            if self.session.standalone:
                self.editor.setActiveEffectByName('Paint')
                self.on_effect_changed()
                self.status.text = '已导入可编辑副本；首次保存时另选输出文件，源分割不改写。'
            else:
                self.status.text = "只读查看；不会创建工作文件或保存标注。"
            return True
        except Exception as exc:
            candidate.close()
            self.error(exc)
            return False
        finally:
            self._loading = False
            slicer.app.restoreOverrideCursor()

    def select_case(self, index):
        if self._loading or index < 0 or index >= len(self.cases) or index == self.current_index:
            return
        if not self.confirm_switch():
            self.case_combo.blockSignals(True)
            self.case_combo.setCurrentIndex(self.current_index)
            self.case_combo.blockSignals(False)
            return
        self._loading = True
        self.annotation_panel.enabled = False
        slicer.app.setOverrideCursor(qt.Qt.WaitCursor)
        try:
            # Restore the saved status when leaving unsaved/discarded edits.
            if self.session.case and not self.session.read_only:
                self.update_case_status(self.session.case,
                    self._case_statuses.get(self.session.case.uid,"待确认"))
            self.detach()
            self.session.close()
            self.current_index = -1
            self.session.load(self.cases[index])
            self.current_index = index
            self.case_combo.blockSignals(True)
            self.case_combo.setCurrentIndex(index)
            self.case_combo.blockSignals(False)
            case = self.session.case
            state = "无需标注" if case.annotation_exempt else annotation_status(self.session.work,case.ranges,self.session.shape[0])
            self._case_statuses[case.uid] = state
            self.update_case_status(case,state)
            self.case_combo.setItemData(index, "\n".join(case.warnings), qt.Qt.ToolTipRole)
            note_text = ((case.note.strip() or "（空）") + " · 无需标注") if case.annotation_exempt else case.note
            self.note_label.toolTip = ""
            self.note_label.text = "原始备注：" + note_text + ("\n提示：" + "；".join(case.warnings) if case.warnings else "")
            self.set_view_mode_controls()
            self.editor.setupViewObservations()
            self.editor.setMRMLSegmentEditorNode(self.session.editor_node)
            self.editor.setSegmentationNode(self.session.work)
            self.editor.setSourceVolumeNode(self.session.volume)
            self.set_doctor_visible(self.doctor_visible.checked)
            self.editor.setCurrentSegmentID(next(iter(named_segments(self.session.work).values())))
            # Run after the native widget has processed the active-effect change.
            self._brush_observer = self.session.editor_node.AddObserver(vtk.vtkCommand.ModifiedEvent, self.brush_parameters_changed, -1.0)
            self.jump_combo.clear()
            self.jump_combo.addItem("跳转范围端点或医生帧…", -1)
            assigned_doctor_frames = set()
            for number, item in enumerate(case.ranges, 1):
                title = f"肿瘤{number} · {item.category} {item.start}–{item.end}"
                endpoints = [(item.start, "起始")]
                if item.middle is not None:
                    endpoints.append((item.middle, "中间帧"))
                endpoints.append((item.end, "结束"))
                for frame, label in endpoints:
                    if frame < self.session.shape[0]:
                        self.jump_combo.addItem(f"{title} · {label}：{frame}", frame)
                for frame in self.session.doctor_frames:
                    if item.contains(int(frame)):
                        self.jump_combo.addItem(f"{title} · 医生参考：{int(frame)}", int(frame))
                        assigned_doctor_frames.add(int(frame))
            for frame in self.session.doctor_frames:
                if int(frame) not in assigned_doctor_frames:
                    self.jump_combo.addItem(f"范围外医生参考：{int(frame)}", int(frame))
            self._updating = True
            self.frame_spin.setRange(0, self.session.shape[0]-1)
            self.frame_slider.setRange(0, self.session.shape[0]-1)
            self._updating = False
            self.issues = []
            self.issue_list.clear()
            self.annotation_panel.enabled = True
            self.attach_view()
            self.editor.setActiveEffectByName("Paint")
            self.on_effect_changed()
            self.status.text = f"已加载；医生参考帧 {len(self.session.doctor_frames)} 个，所有工作帧均可编辑。"
        except Exception as exc:
            self.detach()
            self.session.close()
            self.annotation_panel.enabled = False
            self.error(exc)
        finally:
            self._loading = False
            slicer.app.restoreOverrideCursor()

    def detach(self):
        self._fit_generation += 1
        self.close_readonly_views()
        self.end_space_smart()
        self.remove_frame_wheel_observers()
        self.clear_overlay()
        self._annotation_side_views = []
        if self._slice_observer:
            self._slice_observer[0].RemoveObserver(self._slice_observer[1])
            self._slice_observer = None
        if self._brush_observer and self.session.editor_node:
            self.session.editor_node.RemoveObserver(self._brush_observer)
            self._brush_observer = None
        self.editor.setActiveEffectByName("")
        self.editor.removeViewObservations()
        self.editor.setSegmentationNode(None)
        self.editor.setSourceVolumeNode(None)
        self.editor.setMRMLSegmentEditorNode(self.empty_editor_node)

    def style_annotation(self, annotation):
        annotation.SetMaximumFontSize(18)
        # VTK does not inherit Qt's Chinese fallback fonts. Explicitly provide
        # a Chinese font file on Windows as well as Linux.
        font_candidates = []
        if os.name == "nt":
            windows_fonts = Path(os.environ.get("WINDIR") or os.environ.get("SystemRoot") or "C:/Windows") / "Fonts"
            font_names = ("simhei.ttf", "msyh.ttc", "msyh.ttf", "simsun.ttc", "Deng.ttf")
            font_candidates.extend(windows_fonts / name for name in font_names)
            local_app_data = os.environ.get("LOCALAPPDATA")
            if local_app_data:
                user_fonts = Path(local_app_data) / "Microsoft" / "Windows" / "Fonts"
                font_candidates.extend(user_fonts / name for name in font_names)
        font_candidates.extend(Path(font) for font in (
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc"))
        for font in font_candidates:
            if font.is_file():
                annotation.GetTextProperty().SetFontFamily(vtk.VTK_FONT_FILE)
                annotation.GetTextProperty().SetFontFile(str(font))
                break

    def attach_view(self):
        self.close_readonly_views()
        if self.session.read_only:
            self._annotation_side_views = []
            self._readonly_views = ReadOnlyViews(self)
            self.schedule_fit_views()
            return
        self.remove_frame_wheel_observers()
        manager = slicer.app.layoutManager()
        manager.setLayout(slicer.vtkMRMLLayoutNode.SlicerLayoutFourUpView)
        self.slice_widget = manager.sliceWidget('Red')
        self._annotation_side_views = [manager.sliceWidget(name).sliceView() for name in ('Yellow','Green')]
        slicer.util.setSliceViewerLayers(background=self.session.volume)
        self.set_doctor_visible(self.doctor_visible.checked)
        matrix = self.session.view_matrix()
        center = [(dimension-1)/2 for dimension in self.session.shape[::-1]]
        self._updating = True
        try:
            for name,axis in zip(ReadOnlyViews.NAMES,ReadOnlyViews.AXES):
                view = manager.sliceWidget(name)
                view.sliceController().setVisible(True)
                self.style_annotation(view.sliceView().cornerAnnotation())
                position = center.copy()
                if axis == 2:
                    position[2] = 0
                configure_slice(view,matrix,axis,position)
                if name != 'Red':
                    view.sliceView().cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperLeft,'仅供观察 · 在红色原始帧面标注')
                fit_slice(view)
            node = self.slice_widget.mrmlSliceNode()
            self._plane = [[node.GetSliceToRAS().GetElement(i,j) for j in range(3)] for i in range(3)]
        finally:
            self._updating = False
        self.schedule_fit_views()
        if self._slice_observer:
            self._slice_observer[0].RemoveObserver(self._slice_observer[1])
        self._slice_observer = (node, node.AddObserver(vtk.vtkCommand.ModifiedEvent, self.on_slice_changed))
        interactor = self.slice_widget.sliceView().interactor()
        for event in ("MouseWheelForwardEvent", "MouseWheelBackwardEvent"):
            tag = interactor.AddObserver(event, self.on_frame_wheel, 10.0)
            self._wheel_observers.append((interactor, tag))
            self._wheel_event_tags[event] = tag
        target = min((r.start for r in self.session.case.ranges if r.start < self.session.shape[0]), default=0)
        self.go_to_frame(target)

    def schedule_fit_views(self):
        # Import changes panel geometry and view sizes. Fit after Qt has laid
        # out the final widgets, rather than using the previous viewport size.
        self._fit_generation += 1
        generation, volume = self._fit_generation,self.session.volume
        def fit():
            if generation != self._fit_generation or self.session.volume is not volume or not volume or not volume.GetScene():
                return
            previous = self._updating
            self._updating = True
            controller = self._readonly_views
            if controller:
                controller.busy = True
            try:
                manager = slicer.app.layoutManager()
                for name in ReadOnlyViews.NAMES:
                    view = manager.sliceWidget(name)
                    if view and view.isVisible():
                        fit_slice(view)
            finally:
                self._updating = previous
                if controller:
                    controller.busy = False
        qt.QTimer.singleShot(0,fit)
        qt.QTimer.singleShot(100,fit)

    def remove_frame_wheel_observers(self):
        for interactor, tag in self._wheel_observers:
            interactor.RemoveObserver(tag)
        self._wheel_observers.clear()
        self._wheel_event_tags.clear()

    def on_frame_wheel(self, interactor, event):
        if not self._active or not self.session.case:
            return
        effect = self.editor.activeEffect()
        if effect and effect.name == "SmartContour":
            return
        if interactor.GetControlKey() or interactor.GetShiftKey() or interactor.GetAltKey():
            return
        self.go_to_frame(self._frame + (1 if event == "MouseWheelForwardEvent" else -1))
        # Prevent native scrolling from applying a second, orientation-based step.
        interactor.GetCommand(self._wheel_event_tags[event]).SetAbortFlag(1)

    def go_to_frame(self, frame):
        if self.session.read_only:
            if self._readonly_views and not self._updating:
                self._readonly_views.go_to(frame)
            return
        if self._updating or not self.session.case or not hasattr(self, "slice_widget"):
            return
        frame = max(0, min(int(frame), self.session.shape[0]-1))
        self._updating = True
        try:
            matrix = vtk.vtkMatrix4x4()
            matrix.DeepCopy(self.session.view_matrix())
            point = matrix.MultiplyPoint((0, 0, frame, 1))
            node = self.slice_widget.mrmlSliceNode()
            normal = [node.GetSliceToRAS().GetElement(i, 2) for i in range(3)]
            offset = sum(point[i]*normal[i] for i in range(3))
            self.slice_widget.sliceLogic().SetSliceOffset(offset)
            self._frame = frame
            self.frame_spin.setValue(frame)
            self.frame_slider.setValue(frame)
        finally:
            self._updating = False
        self.update_frame_text()

    def on_slice_changed(self, caller=None, event=None):
        if self._updating or not self.session.case or not self._active:
            return
        node = self.slice_widget.mrmlSliceNode()
        slice_matrix = node.GetSliceToRAS()
        # Keep editing in the original frame plane even if another module rotates it.
        if any(abs(slice_matrix.GetElement(i, j)-self._plane[i][j]) > 1e-6 for i in range(3) for j in range(3)):
            self._updating = True
            for i in range(3):
                for j in range(3):
                    slice_matrix.SetElement(i, j, self._plane[i][j])
            node.UpdateMatrices()
            self._updating = False
        inverse = vtk.vtkMatrix4x4()
        vtk.vtkMatrix4x4.Invert(self.session.view_matrix(),inverse)
        ijk = inverse.MultiplyPoint(tuple(slice_matrix.GetElement(i, 3) for i in range(3)) + (1,))
        self.go_to_frame(round(ijk[2]))

    def update_frame_text(self):
        if self.session.read_only and self._readonly_views:
            self._readonly_views.sync_controls()
            return
        frame = self._frame
        matches = [f"肿瘤{number} · {r.category} {r.start}–{r.end}"
                   for number, r in enumerate(self.session.case.ranges, 1) if r.contains(frame)]
        locked = frame in self.session.doctor_frames
        exempt = self.session.case.annotation_exempt
        text = f"帧索引 {frame} · 第 {frame+1}/{self.session.shape[0]} 帧\n" + ("无需标注" if exempt else (" / ".join(matches) or "表格范围外"))
        text += "\n医生参考帧 · 可重新标注" if locked else "\n可编辑"
        if self.session.read_only:
            text = f"帧索引 {frame} · 第 {frame+1}/{self.session.shape[0]} 帧\n只读查看" + (" · 分割非空帧" if locked else "")
        for number, item in enumerate(self.session.case.ranges, 1):
            if item.contains(frame):
                references = [str(int(k)) for k in self.session.doctor_frames if item.contains(int(k))]
                text += f"\n肿瘤{number} 医生参考帧：" + (", ".join(references) or "未找到")
        if self.session.standalone:
            text = f'帧索引 {frame} · 第 {frame+1}/{self.session.shape[0]} 帧\n独立标注 · 所有帧可编辑'
        self.frame_label.text = text
        annotation = self.slice_widget.sliceView().cornerAnnotation()
        title = self.session.case.uid
        if (self.session.read_only or self.session.standalone) and len(title) > 48:
            title = title[:22] + "…" + title[-22:]
        annotation.SetText(vtk.vtkCornerAnnotation.UpperLeft, title + "\n" + text)
        range_text = "标注范围（每行一个肿瘤，帧索引）\n" + (
            "\n".join(("▶ " if item.contains(frame) else "") +
                      f"肿瘤{number} · {item.category}：{item.start}–{item.end}" +
                      (f" · 中间帧 {item.middle}" if item.middle is not None else "")
                      for number, item in enumerate(self.session.case.ranges, 1))
            or ("无需标注" if exempt else "未解析到标注范围，请核对原始备注"))
        annotation.SetText(vtk.vtkCornerAnnotation.UpperRight, "只读查看 · 无表格范围" if self.session.read_only else ("独立标注 · 无表格范围" if self.session.standalone else range_text))
        self.slice_widget.sliceView().scheduleRender()

    def clear_overlay(self):
        for view in self._annotation_side_views:
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperLeft,'')
            view.cornerAnnotation().SetText(vtk.vtkCornerAnnotation.UpperRight,'')
            view.scheduleRender()
        if hasattr(self, "slice_widget"):
            annotation = self.slice_widget.sliceView().cornerAnnotation()
            annotation.SetText(vtk.vtkCornerAnnotation.UpperLeft, "")
            annotation.SetText(vtk.vtkCornerAnnotation.UpperRight, "")
            self.slice_widget.sliceView().scheduleRender()

    def jump_selected(self, index):
        frame = self.jump_combo.itemData(index)
        if frame is not None and int(frame) >= 0:
            if self._readonly_views:
                self._readonly_views.axes['Red'] = 2
                self._readonly_views.configure()
                self._readonly_views.activate('Red')
            self.go_to_frame(int(frame))

    def size_changed(self, effect, value):
        slicer.app.settings().setValue("BreastContour/" + effect + "Pixels", value)
        self.apply_brush()

    def begin_space_smart(self):
        if self._space_smart or not self._active or not self.session.case or self.session.read_only:
            return
        effect = self.editor.activeEffect()
        self._space_restore_effect = effect.name if effect else ""
        self._space_smart = True
        self.editor.setActiveEffectByName("SmartContour")
        self.on_effect_changed()
        effect = self.editor.activeEffect()
        if effect and effect.name == "SmartContour":
            # Preview at the last image mouse position without requiring movement.
            effect.self().processInteractionEvents(
                self.slice_widget.sliceView().interactor(),
                vtk.vtkCommand.MouseMoveEvent, self.slice_widget)
        else:
            self.end_space_smart()

    def end_space_smart(self):
        if not self._space_smart:
            return
        restore = self._space_restore_effect
        self._space_smart = False
        self._space_restore_effect = ""
        effect = self.editor.activeEffect()
        if effect and effect.name == "SmartContour":
            effect.self().clear()
        self.editor.setActiveEffectByName(restore)
        self.on_effect_changed()

    def on_effect_changed(self):
        effect = self.editor.activeEffect()
        self._last_effect = effect.name if effect else None
        if effect and effect.name == "SmartContour":
            implementation = effect.self()
            implementation.message_callback = self.smart_message
            implementation.threshold_callback = self.sync_smart_tolerance
            implementation.set_tolerance(self.smart_tolerance.value)
            implementation.set_reference_radius(self.smart_radius.value)
        self.apply_brush()
        self.hide_native_options()

    def smart_message(self, message):
        self.status.text = message

    def sync_smart_tolerance(self, value):
        old = self.smart_tolerance.blockSignals(True)
        self.smart_tolerance.setValue(value)
        self.smart_tolerance.blockSignals(old)

    def smart_tolerance_changed(self, value):
        slicer.app.settings().setValue("BreastContour/SmartTolerance", value)
        effect = self.editor.activeEffect() if hasattr(self, "editor") else None
        if effect and effect.name == "SmartContour":
            effect.self().set_tolerance(value)

    def smart_radius_changed(self, value):
        slicer.app.settings().setValue("BreastContour/SmartRadius", value)
        effect = self.editor.activeEffect() if hasattr(self, "editor") else None
        if effect and effect.name == "SmartContour":
            effect.self().set_reference_radius(value)

    def hide_native_options(self):
        # Native options include shared size and sphere controls; our two pixel
        # controls replace them. Paint/Erase buttons and segment selection stay.
        for child in self.editor.findChildren("QWidget"):
            if str(child.objectName) in ("OptionsGroupBox", "EffectsOptionsFrame"):
                child.hide()

    def brush_parameters_changed(self, caller=None, event=None):
        if self._brush_busy or not self.session.volume:
            return
        effect = self.editor.activeEffect()
        if (effect.name if effect else None) != self._last_effect:
            self.on_effect_changed()
        elif effect and effect.name in ("Paint", "Erase"):
            # Our two persistent pixel controls own diameter; native shared
            # parameters must never overwrite the other tool's preference.
            self.apply_brush()
            self.hide_native_options()

    def apply_brush(self):
        if self._brush_busy or not self.session.volume:
            return
        effect = self.editor.activeEffect()
        if not effect or effect.name not in ("Paint", "Erase"):
            return
        self._brush_busy = True
        try:
            pixels = self.paint_size.value if effect.name == "Paint" else self.erase_size.value
            effect.setCommonParameter("BrushDiameterIsRelative", 0)
            effect.setCommonParameter("BrushSphere", 0)
            effect.setCommonParameter("EditIn3DViews", 0)
            effect.setCommonParameter("BrushPixelMode", 0)
            effect.setCommonParameter("BrushAbsoluteDiameter", pixels * sum(self.session.view_matrix().GetElement(i,0)**2 for i in range(3))**0.5)
            effect.setParameter("ColorSmudge", 0)
            if effect.name == "Erase":
                effect.setParameter("EraseAllSegments", 0)
        finally:
            self._brush_busy = False

    def readonly_opacity_changed(self, value):
        self.readonly_opacity_label.text = f'分割不透明度：{value}%'
        self.session.set_readonly_opacity(value/100.0)

    def temporary_fill_changed(self, enabled):
        if not self.session.read_only:
            return
        slicer.app.setOverrideCursor(qt.Qt.WaitCursor)
        try:
            self.session.set_temporary_fill(enabled)
            self.temporary_fill_button.text = '取消临时填充' if enabled else '临时填充轮廓（不保存）'
        except Exception as exc:
            old = self.temporary_fill_button.blockSignals(True)
            self.temporary_fill_button.checked = self.session.fill_preview is not None
            self.temporary_fill_button.blockSignals(old)
            self.error(exc)
        finally:
            slicer.app.restoreOverrideCursor()

    def set_doctor_visible(self, visible):
        self.session.set_doctor_visibility(visible)

    def on_data_changed(self, repaired):
        self.save_button.enabled = True
        self.status.text = "当前标注未保存；已有检查结果需重新检查。"

    def update_case_status(self, case, state):
        for index, item in enumerate(self.cases):
            if item.uid == case.uid and index < self.case_combo.count:
                self.case_combo.setItemText(index,("⚠ " if case.warnings else "") + case.uid + " [" + state + "]")
                break

    def checked_case_status(self, issues):
        if self.session.case.annotation_exempt:
            return "无需标注"
        return "待确认" if any(i.kind == "待确认空帧" for i in issues) else "已有结果"

    def run_check(self):
        if not self.session.case or self.session.read_only:
            return None
        effect = self.editor.activeEffect()
        restore_effect = effect.name if effect else "Paint"
        self.editor.setActiveEffectByName("")
        slicer.app.setOverrideCursor(qt.Qt.WaitCursor)
        self.status.text = "正在检查轮廓…"
        slicer.app.processEvents(qt.QEventLoop.ExcludeUserInputEvents)
        try:
            self.issues = self.session.check()
            state = self.checked_case_status(self.issues)
            self.update_case_status(self.session.case,state)
            self.issue_list.clear()
            for issue in self.issues:
                suffix = ""
                self.issue_list.addItem(f"{issue.frame} · {issue.segment or '所有分段'} · {issue.kind}{suffix}")
                self.issue_list.item(self.issue_list.count-1).setToolTip(issue.detail)
            self.status.text = f"检查完成：{len(self.issues)} 条待复核提示。检查不会修改轮廓。"
            return self.issues
        except Exception as exc:
            self.error(exc)
            return None
        finally:
            slicer.app.restoreOverrideCursor()
            self.editor.setActiveEffectByName(restore_effect)
            self.on_effect_changed()

    def issue_selected(self, index):
        if 0 <= index < len(self.issues):
            issue = self.issues[index]
            if issue.segment:
                self.editor.setCurrentSegmentID(named_segments(self.session.work)[issue.segment])
            self.go_to_frame(issue.frame)

    def save(self):
        if not self.session.case or self.session.read_only or self._loading:
            return False
        first_output = self.session.standalone and self.session.case.output is None
        if first_output:
            suggestion = self.session.case.image.parent/'Segment-edited.seg.nrrd'
            filename = qt.QFileDialog.getSaveFileName(slicer.util.mainWindow(),'保存独立工作分割',str(suggestion),'分割文件 (*.seg.nrrd *.nrrd)')
            if not filename:
                return False
            output = Path(str(filename)).expanduser().resolve()
            if not output.name.lower().endswith('.nrrd'):
                output = Path(str(output)+'.seg.nrrd')
            sources = (self.session.case.image,self.session.case.doctor)
            if any(source is not None and (output == source or (output.exists() and source.exists() and output.samefile(source))) for source in sources):
                self.error('请另选输出文件，不能覆盖源图像或源分割。')
                return False
            self.session.case.output = output
        issues = self.run_check()
        if issues is None:
            if first_output:
                self.session.case.output = None
            return False
        if issues:
            box = qt.QMessageBox(slicer.util.mainWindow())
            box.setWindowTitle("保存前复核")
            box.setText(f"发现 {len(issues)} 条提示，允许保存尚未完成的标注。")
            proceed = box.addButton("仍然保存", qt.QMessageBox.AcceptRole)
            back = box.addButton("返回修正", qt.QMessageBox.RejectRole)
            box.setDefaultButton(back)
            box.exec()
            if box.clickedButton() != proceed:
                if first_output:
                    self.session.case.output = None
                return False
        effect = self.editor.activeEffect()
        restore_effect = effect.name if effect else "Paint"
        slicer.app.setOverrideCursor(qt.Qt.WaitCursor)
        self.editor.setActiveEffectByName("")
        try:
            backup = self.session.save()
            state = self.checked_case_status(issues)
            self._case_statuses[self.session.case.uid] = state
            self.update_case_status(self.session.case,state)
            self.status.text = "已保存：" + str(self.session.case.output) + ("\n旧结果备份：" + backup.name if backup else "")
            return True
        except Exception as exc:
            if first_output:
                self.session.case.output = None
            self.error(exc)
            return False
        finally:
            slicer.app.restoreOverrideCursor()
            self.editor.setActiveEffectByName(restore_effect)
            self.on_effect_changed()

    def on_scene_close(self, caller=None, event=None):
        self.detach()
        self.session.close()
        self.current_index = -1
        self.annotation_panel.enabled = False
        self.frame_label.text = "场景已关闭，请重新选择病例"


class SaveKeyFilter(qt.QObject):
    def __init__(self, widget):
        super().__init__(slicer.app)
        self.widget = widget

    def eventFilter(self, obj, event):
        kind = event.type()
        widget = self.widget
        if widget._active and not widget.session.read_only and widget.session.case:
            drawing = (kind in (qt.QEvent.MouseButtonPress,qt.QEvent.MouseButtonRelease,qt.QEvent.MouseButtonDblClick) and event.button() == qt.Qt.LeftButton) or (kind == qt.QEvent.MouseMove and bool(event.buttons() & qt.Qt.LeftButton))
            if drawing and widget.editor.activeEffect():
                target = obj
                while target is not None:
                    if target in widget._annotation_side_views:
                        event.accept()
                        return True
                    target = target.parent()
        # Release may arrive after focus moved or a dialog/module opened.
        if widget._space_smart:
            if kind in (qt.QEvent.ApplicationDeactivate, qt.QEvent.WindowDeactivate):
                widget.end_space_smart()
            elif kind == qt.QEvent.Show and obj.inherits("QDialog"):
                widget.end_space_smart()
            elif kind == qt.QEvent.KeyRelease and event.key() == qt.Qt.Key_Space:
                if not event.isAutoRepeat():
                    widget.end_space_smart()
                event.accept()
                return True
        if not self.widget._active or not self.widget.session.case or slicer.app.activeModalWidget():
            return False
        if kind in (qt.QEvent.ShortcutOverride, qt.QEvent.KeyPress) and event.key() == qt.Qt.Key_Space:
            if widget._space_smart:
                event.accept()
                return True
            if event.modifiers() != qt.Qt.NoModifier:
                return False
            # Preserve ordinary spaces and button activation in the Qt panel.
            target = obj
            in_image = False
            editing_text = False
            while target is not None:
                if any(target.inherits(name) for name in
                       ("QLineEdit", "QAbstractSpinBox", "QTextEdit", "QPlainTextEdit")):
                    editing_text = True
                if target == getattr(widget, "slice_widget", None):
                    in_image = True
                    break
                target = target.parent()
            focus = slicer.app.focusWidget()
            while focus is not None:
                if any(focus.inherits(name) for name in
                       ("QLineEdit", "QAbstractSpinBox", "QTextEdit", "QPlainTextEdit")):
                    editing_text = True
                    break
                focus = focus.parent()
            if editing_text:
                return False
            if not in_image and not editing_text and hasattr(widget, "slice_widget"):
                view = widget.slice_widget.sliceView()
                in_image = view.isVisible() and view.rect.contains(view.mapFromGlobal(qt.QCursor.pos()))
            if not in_image:
                return False
            event.accept()
            if kind == qt.QEvent.KeyPress and not event.isAutoRepeat():
                widget.begin_space_smart()
            return True
        if event.type() in (qt.QEvent.ShortcutOverride, qt.QEvent.KeyPress):
            if event.key() in (qt.Qt.Key_S, qt.Qt.Key_Z) and event.modifiers() == qt.Qt.ControlModifier:
                event.accept()
                if event.type() == qt.QEvent.KeyPress and not event.isAutoRepeat():
                    if event.key() == qt.Qt.Key_S:
                        self.widget.save()
                    else:
                        if not widget.session.read_only:
                            self.widget.editor.undo()
                return True
        return False
