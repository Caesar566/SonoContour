"""Synthetic read-only viewer lifecycle and UI regression; inputs stay unchanged."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import hashlib
import tempfile
import traceback
import numpy as np
import qt
import vtk
import slicer
from BreastContourLib.runtime import CaseSession, remove_node


def run():
    slicer.util.selectModule('BreastContour')
    widget = slicer.modules.breastcontour.widgetRepresentation().self()
    with tempfile.TemporaryDirectory(prefix='readonly-view-') as directory:
        root = Path(directory)
        image_path = root/('very_long_image_' + 'name_'*25 + '.nrrd')
        segmentation_path = root/('very_long_segmentation_' + 'name_'*25 + '.seg.nrrd')
        volume = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLScalarVolumeNode')
        segmentation = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLSegmentationNode')
        try:
            slicer.util.updateVolumeFromArray(volume,np.arange(4*30*40,dtype=np.int16).reshape(4,30,40))
            volume.CreateDefaultDisplayNodes()
            segmentation.CreateDefaultDisplayNodes()
            segmentation.SetReferenceImageGeometryParameterFromVolumeNode(volume)
            sid = segmentation.GetSegmentation().AddEmptySegment('lesion','lesion')
            mask = np.zeros((4,30,40),dtype=np.uint8)
            mask[2,10:20,12:25] = 1
            slicer.util.updateSegmentBinaryLabelmapFromArray(mask,segmentation,sid,volume)
            assert slicer.util.saveNode(volume,str(image_path))
            assert slicer.util.saveNode(segmentation,str(segmentation_path))
            volume.SetOrigin(10,0,0)
            bad_path = root/'different geometry.nrrd'
            assert slicer.util.saveNode(volume,str(bad_path))
        finally:
            remove_node(segmentation);remove_node(volume)
        def hashes():
            return {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}
        before = hashes()
        panel_minimum = widget.parent.minimumSizeHint.width()
        errors = []
        # Exercise construction of the actual file-selection dialog.
        qt.QTimer.singleShot(100,lambda:slicer.app.activeModalWidget().reject())
        widget.choose_view_files(editable=False)
        with patch.object(widget,'error',lambda exc:errors.append(str(exc))):
            def confirm_dialog():
                dialog = slicer.app.activeModalWidget()
                slicer.util.findChild(dialog,'readonlyImagePath').currentPath = str(image_path)
                slicer.util.findChild(dialog,'readonlySegmentationPath').currentPath = str(segmentation_path)
                button = slicer.util.findChild(dialog,'readonlyLoadButton')
                assert button.visible and button.enabled
                button.click()
            qt.QTimer.singleShot(100,confirm_dialog)
            widget.choose_view_files(editable=False)
            assert widget.session.case is not None
            slicer.app.processEvents()
            assert widget.slice_widget.sliceController().visible
            assert widget.parent.minimumSizeHint.width() <= panel_minimum + 20
            assert str(image_path) in widget.note_label.toolTip
            assert len(widget.note_label.text) < 180
            assert widget.session.read_only and widget.session.work is None
            assert widget.session.editor_node is None
            assert not widget.session.volume.GetSaveWithScene()
            assert not widget.session.doctor.GetSaveWithScene()
            assert widget.editor.segmentationNode() is None
            assert not widget.editor.enabled and not widget.save_button.enabled
            assert widget.annotation_panel.enabled and widget.frame_spin.enabled
            assert widget.session.doctor_frames.tolist() == [2]
            widget.exit();widget.enter()
            assert not widget.editor.activeEffect()
            widget.go_to_frame(2)
            assert widget._frame == 2 and '只读查看' in widget.frame_label.text
            assert '分割非空帧' in widget.frame_label.text
            matrix = vtk.vtkMatrix4x4()
            matrix.DeepCopy(widget.session.view_matrix())
            point = matrix.MultiplyPoint((0,0,1,1))
            plane = widget.slice_widget.mrmlSliceNode().GetSliceToRAS()
            offset = sum(point[i]*plane.GetElement(i,2) for i in range(3))
            widget.slice_widget.sliceLogic().SetSliceOffset(offset)
            assert widget._frame == 1 and widget.frame_spin.value == 1
            widget.go_to_frame(2)
            widget.begin_space_smart()
            assert not widget._space_smart
            assert widget.run_check() is None and not widget.save()
            for method in (widget.session.check,widget.session.save):
                try: method()
                except RuntimeError: pass
                else: raise AssertionError('Read-only mutation must be rejected')
            widget.set_doctor_visible(False)
            assert not widget.session.doctor.GetDisplayNode().GetVisibility()
            widget.set_doctor_visible(True)
            assert widget.session.doctor.GetDisplayNode().GetVisibility()
            interactor = widget.slice_widget.sliceView().interactor()
            interactor.InvokeEvent('MouseWheelForwardEvent')
            assert widget._frame == 3
            interactor.InvokeEvent('MouseWheelBackwardEvent')
            assert widget._frame == 2
            for key in (qt.Qt.Key_S,qt.Qt.Key_Z):
                event = qt.QKeyEvent(qt.QEvent.KeyPress,key,qt.Qt.ControlModifier)
                assert widget.save_filter.eventFilter(widget.slice_widget.sliceView(),event)
            corrupt = root/'broken.nrrd'
            corrupt.write_bytes(b'not a medical image')
            before = hashes()
            active = widget.session
            count = slicer.mrmlScene.GetNumberOfNodes()
            assert not widget.open_view(root/'missing.dcm',segmentation_path)
            assert widget.session is active and widget._frame == 2
            assert slicer.mrmlScene.GetNumberOfNodes() == count
            assert not widget.open_view(bad_path,segmentation_path)
            assert widget.session is active and widget._frame == 2
            assert slicer.mrmlScene.GetNumberOfNodes() == count
            assert not widget.open_view(image_path,root/'missing.seg.nrrd')
            assert not widget.open_view(corrupt)
            assert widget.session is active and widget._frame == 2
            assert slicer.mrmlScene.GetNumberOfNodes() == count
            assert errors
            with patch.object(widget,'confirm_switch',return_value=False):
                assert not widget.open_view(image_path)
            assert widget.session is active
            for _ in range(3):
                assert widget.open_view(image_path,segmentation_path)
                assert slicer.mrmlScene.GetNumberOfNodes() == count
            assert widget.open_view(image_path)
            assert widget.session.doctor is None and not widget.doctor_visible.enabled
            assert widget.jump_combo.count == 1
            assert hashes() == before
            case = SimpleNamespace(uid='synthetic',image=image_path,doctor=segmentation_path,
                output=root/'Segment.nrrd',ranges=[],note='2类 0-3',review_category='',
                annotation_exempt=False,warnings=[])
            widget.cases = [case]
            widget.case_combo.blockSignals(True)
            widget.case_combo.clear();widget.case_combo.addItem('synthetic')
            widget.case_combo.blockSignals(False)
            widget.select_case(0)
            assert not widget.session.read_only and widget.editor.enabled, errors
            assert widget.session.work is not None and widget.session.editor_node is not None
            assert widget.session.case is case and case.output.is_file()
            assert widget.editor.activeEffect().name == 'Paint'
            loop = qt.QEventLoop();qt.QTimer.singleShot(200,loop.quit);loop.exec()
            assert slicer.app.layoutManager().layout == slicer.vtkMRMLLayoutNode.SlicerLayoutFourUpView
            from BreastContourLib.runtime import matrix_array
            world = matrix_array(widget.session.view_matrix())
            selected = matrix_array(widget.slice_widget.mrmlSliceNode().GetSliceToRAS())[:,3]
            actual_index = (np.linalg.inv(world)@selected)[2]
            assert abs(actual_index-widget._frame) < 1e-6
            basis = world[:3,:3]/np.linalg.norm(world[:3,:3],axis=0)
            expected = slicer.vtkMRMLSliceNode()
            expected.SetSliceToRASByNTP(*(list(basis[:,0])+list(basis[:,1])+[0,0,0,0]))
            base = matrix_array(expected.GetSliceToRAS())[:3,:3];base[:,1:] *= -1
            yellow = slicer.app.layoutManager().sliceWidget('Yellow')
            actual = matrix_array(yellow.mrmlSliceNode().GetSliceToRAS())[:3,:3]
            np.testing.assert_allclose(actual[:,0],base[:,1],atol=1e-10)
            np.testing.assert_allclose(actual[:,1],-base[:,0],atol=1e-10)
            from itertools import product
            dimensions = widget.session.shape[::-1]
            corners = np.array([(*p,1) for p in product(*[(-0.5,d-0.5) for d in dimensions])]).T
            for name in ('Red','Yellow','Green'):
                view = slicer.app.layoutManager().sliceWidget(name)
                node = view.mrmlSliceNode()
                plane = np.linalg.inv(matrix_array(node.GetSliceToRAS()))@world@corners
                span = np.ptp(plane[:2],axis=1)
                fov = np.array(node.GetFieldOfView()[:2])
                coverage = float(np.max(span/fov))
                # Native fit includes viewport borders; allow window-size rounding.
                assert 0.80 < coverage < 1.15,(name,coverage)
            event = qt.QMouseEvent(qt.QEvent.MouseButtonPress,qt.QPointF(10,10),qt.Qt.LeftButton,qt.Qt.LeftButton,qt.Qt.NoModifier)
            assert widget.save_filter.eventFilter(yellow.sliceView(),event)
            assert widget.session.view_preset
            assert widget.view_options.visible
            assert widget.annotation_panel.layout().indexOf(widget.editor) < widget.annotation_panel.layout().indexOf(widget.view_options)
            widget.go_to_frame(2)
            widget.view_aspect.setCurrentIndex(2)
            for field,value in zip(widget.view_spacing_inputs,(0.22,0.22,0.66)):
                field.setValue(value)
            widget.apply_spacing_button.click()
            assert widget._frame == 2
            sid = widget.editor.currentSegmentID()
            annotation = np.zeros(widget.session.shape,np.uint8)
            annotation[2,10,12:20] = 1
            slicer.util.updateSegmentBinaryLabelmapFromArray(annotation,widget.session.work,sid,widget.session.volume)
            with patch.object(widget,'run_check',return_value=[]):
                assert widget.save()
            reloaded = slicer.util.loadSegmentation(str(case.output),{'show':False})
            try:
                widget.session.validate_geometry(reloaded)
                np.testing.assert_array_equal(widget.session.array('lesion',reloaded),annotation)
            finally:
                remove_node(reloaded)
            after_edit = hashes()
            assert all(after_edit[name] == digest for name,digest in before.items())
            assert widget.open_view(image_path,segmentation_path)
            assert widget.session.read_only and widget.current_index == -1
            assert not widget.save_button.enabled
            assert hashes() == after_edit
            widget.on_scene_close()
            assert widget.session.case is None
            assert not widget.annotation_panel.enabled
        print('READONLY VIEW PASSED')


try:
    run()
except Exception:
    traceback.print_exc()
    slicer.util.exit(1)
else:
    slicer.util.exit(0)
