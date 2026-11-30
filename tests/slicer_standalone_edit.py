"""No-XLSX editing uses an independent copy and explicit output selection."""
from pathlib import Path
from unittest.mock import patch
import hashlib
import tempfile
import traceback
import numpy as np
import qt
import slicer
import vtk
from BreastContourLib.runtime import remove_node, named_segments


def run():
    slicer.util.selectModule('BreastContour')
    widget = slicer.modules.breastcontour.widgetRepresentation().self()
    widget.enter()
    with tempfile.TemporaryDirectory(prefix='standalone-edit-') as directory:
        root = Path(directory)
        image = root/'image.nrrd';seg = root/'original.seg.nrrd'
        volume = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLScalarVolumeNode')
        reference = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLSegmentationNode')
        original = np.zeros((4,60,80),np.uint8)
        original[1,15,20:40] = original[1,34,20:40] = 1
        original[1,15:35,20] = original[1,15:35,39] = 1
        try:
            pixels = np.full(original.shape,180,np.uint8);pixels[:,15:35,20:40] = 40
            slicer.util.updateVolumeFromArray(volume,pixels)
            volume.SetSpacing(0.2,0.2,1)
            volume.CreateDefaultDisplayNodes()
            reference.CreateDefaultDisplayNodes()
            reference.SetReferenceImageGeometryParameterFromVolumeNode(volume)
            sid = reference.GetSegmentation().AddEmptySegment('lesion','lesion',(1,0,0))
            slicer.util.updateSegmentBinaryLabelmapFromArray(original,reference,sid,volume)
            assert slicer.util.saveNode(volume,str(image))
            assert slicer.util.saveNode(reference,str(seg))
        finally:
            remove_node(reference);remove_node(volume)
        before = {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}
        def confirm():
            dialog = slicer.app.activeModalWidget()
            slicer.util.findChild(dialog,'readonlyImagePath').currentPath = str(image)
            slicer.util.findChild(dialog,'readonlySegmentationPath').currentPath = str(seg)
            slicer.util.findChild(dialog,'readonlyLoadButton').click()
        qt.QTimer.singleShot(100,confirm)
        widget.choose_view_files()
        session = widget.session
        assert session.standalone and not session.read_only
        assert widget.editor.enabled and widget.save_button.enabled
        assert session.dirty and session.case.output is None
        assert session.work is not session.doctor
        assert session.work.GetDisplayNode().GetVisibility()
        np.testing.assert_array_equal(session.array('lesion'),original)
        np.testing.assert_array_equal(session.array('lesion',session.doctor),original)
        session.enforce()
        assert not any(i.kind == '待确认空帧' for i in session.check())
        assert '独立标注' in widget.frame_label.text
        assert set(p.name for p in root.iterdir()) == set(before)
        # Native Paint/Erase and shortcut undo act on the work copy only.
        loop = qt.QEventLoop();qt.QTimer.singleShot(200,loop.quit);loop.exec()
        widget.go_to_frame(2)
        def native_event(y,x,event):
            point = session.view_matrix().MultiplyPoint((x,y,widget._frame,1))
            inverse = vtk.vtkMatrix4x4();inverse.DeepCopy(widget.slice_widget.mrmlSliceNode().GetXYToRAS());inverse.Invert()
            xy = inverse.MultiplyPoint(point)
            interactor = widget.slice_widget.sliceView().interactor()
            interactor.SetEventPosition(round(xy[0]),round(xy[1]));interactor.InvokeEvent(event)
        previous_diameter = widget.paint_size.value
        try:
            widget.paint_size.value = 3
            native_event(25,30,'MouseMoveEvent');native_event(25,30,'LeftButtonPressEvent');native_event(25,30,'LeftButtonReleaseEvent')
            assert session.array('lesion')[2].any()
            qt.QApplication.sendEvent(slicer.util.mainWindow(),qt.QKeyEvent(qt.QEvent.KeyPress,qt.Qt.Key_Z,qt.Qt.ControlModifier))
            np.testing.assert_array_equal(session.array('lesion'),original)
        finally:
            widget.paint_size.value = previous_diameter
        # Smart contour uses the same editor and original-frame coordinate mapping.
        widget.begin_space_smart()
        effect = widget.editor.activeEffect().self()
        native_event(25,30,'MouseMoveEvent')
        loop = qt.QEventLoop();qt.QTimer.singleShot(100,loop.quit);loop.exec()
        assert effect.candidate is not None and effect.candidate.valid
        expected = effect.candidate.contour.copy()
        native_event(25,30,'LeftButtonPressEvent');native_event(25,30,'LeftButtonReleaseEvent')
        np.testing.assert_array_equal(session.array('lesion')[2],expected)
        widget.end_space_smart()
        np.testing.assert_array_equal(session.array('lesion',session.doctor),original)
        with patch.object(qt.QFileDialog,'getSaveFileName',return_value=''):
            assert not widget.save()
        assert session.dirty and session.case.output is None
        output = root/'edited.seg.nrrd'
        with patch.object(qt.QFileDialog,'getSaveFileName',return_value=str(output)), patch.object(widget,'run_check',return_value=None):
            assert not widget.save()
        assert session.case.output is None and not output.exists()
        with patch.object(qt.QFileDialog,'getSaveFileName',return_value=str(output)):
            assert widget.save()
        assert not session.dirty and session.case.output == output
        reopened = slicer.util.loadSegmentation(str(output),{'show':False})
        try:
            session.validate_geometry(reopened)
            np.testing.assert_array_equal(session.array('lesion',reopened),session.array('lesion'))
        finally:remove_node(reopened)
        assert not list(root.glob('*.backup-*'))
        assert widget.save()
        assert list(root.glob('*.backup-*'))
        session.case.output = seg
        try:session.save()
        except ValueError:pass
        else:raise AssertionError('Source overwrite accepted')
        session.case.output = output
        assert all(hashlib.sha256((root/name).read_bytes()).hexdigest() == value for name,value in before.items())
        assert widget.open_view(image,None,editable=True)
        assert widget.session.doctor is None
        assert len(named_segments(widget.session.work)) == 1
        assert not widget.session.array('Segment_1').any()
        # Discarding a no-segmentation edit switches back to the existing readonly scene workflow.
        with patch.object(widget,'confirm_switch',return_value=False):
            assert not widget.open_view(image,seg)
        assert widget.session.standalone and widget.session.dirty
        with patch.object(widget,'confirm_switch',return_value=True):
            assert widget.open_view(image,seg)
        assert widget.session.read_only and not widget.session.standalone
        def preview_dialog():
            dialog = slicer.app.activeModalWidget()
            slicer.util.findChild(dialog,'readonlyImagePath').currentPath = str(image)
            slicer.util.findChild(dialog,'readonlySegmentationPath').currentPath = str(seg)
            slicer.util.findChild(dialog,'standalonePreviewButton').click()
        qt.QTimer.singleShot(100,preview_dialog)
        widget.choose_view_files()
        assert widget.session.read_only and widget.readonly_display_controls.visible
        widget.detach();widget.session.close()
    print('STANDALONE EDIT PASSED')


try:
    run()
except Exception:
    traceback.print_exc()
    slicer.util.exit(1)
else:
    slicer.util.exit(0)
