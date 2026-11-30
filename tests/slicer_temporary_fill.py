"""Temporary 2D filling and shared opacity never change input segmentations."""
from pathlib import Path
import hashlib
import tempfile
import traceback
import numpy as np
import slicer
from BreastContourLib.runtime import remove_node, named_segments


def run():
    slicer.util.selectModule('BreastContour')
    widget = slicer.modules.breastcontour.widgetRepresentation().self()
    widget.enter()
    with tempfile.TemporaryDirectory(prefix='temporary-fill-') as directory:
        root = Path(directory)
        volume = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLScalarVolumeNode')
        source = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLSegmentationNode')
        masks = {}
        try:
            slicer.util.updateVolumeFromArray(volume,np.zeros((4,48,64),np.uint8))
            volume.CreateDefaultDisplayNodes()
            source.CreateDefaultDisplayNodes()
            source.SetReferenceImageGeometryParameterFromVolumeNode(volume)
            for name,color in (('first',(1,0,0)),('second',(0,1,0))):
                sid = source.GetSegmentation().AddEmptySegment(name,name,color)
                mask = np.zeros((4,48,64),np.uint8)
                mask[0,10,10:31] = mask[0,30,10:31] = 1
                mask[0,10:31,10] = mask[0,10:31,30] = 1
                mask[1] = mask[0];mask[1,10,18:22] = 0
                mask[2,12:18,40:46] = 1
                if name == 'second': mask = np.roll(mask,8,axis=2)
                masks[name] = mask
                slicer.util.updateSegmentBinaryLabelmapFromArray(mask,source,sid,volume)
            image_path = root/'ultrasound.nrrd';seg_path = root/'contours.seg.nrrd'
            assert slicer.util.saveNode(volume,str(image_path))
            assert slicer.util.saveNode(source,str(seg_path))
        finally:
            remove_node(source);remove_node(volume)
        before = {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}
        assert widget.open_view(image_path,seg_path)
        session = widget.session
        assert widget.readonly_display_controls.visible
        assert widget.readonly_opacity_slider.value == 35
        count = slicer.mrmlScene.GetNumberOfNodes()
        for _ in range(2):
            widget.temporary_fill_button.click()
            preview = session.fill_preview
            assert preview is not None and not preview.GetSaveWithScene()
            assert preview.GetHideFromEditors()
            assert preview.GetTransformNodeID() == session.doctor.GetTransformNodeID()
            session.validate_geometry(preview)
            assert not session.doctor.GetDisplayNode().GetVisibility()
            assert preview.GetDisplayNode().GetVisibility()
            for name,mask in masks.items():
                offset = 8 if name == 'second' else 0
                filled = session.array(name,preview)
                assert filled[0,20,20+offset] == 1
                np.testing.assert_array_equal(filled[1],mask[1])
                np.testing.assert_array_equal(filled[2],mask[2])
                assert not filled[3].any()
                np.testing.assert_array_equal(session.array(name,session.doctor),mask)
                segment = preview.GetSegmentation().GetSegment(named_segments(preview)[name])
                assert tuple(segment.GetColor()) == ((1,0,0) if name == 'first' else (0,1,0))
            for value in (0,20,100,55):
                widget.readonly_opacity_slider.setValue(value)
                assert abs(preview.GetDisplayNode().GetOpacity2DFill()-value/100) < 1e-8
            widget.doctor_visible.checked = False
            assert not preview.GetDisplayNode().GetVisibility()
            widget.doctor_visible.checked = True
            assert preview.GetDisplayNode().GetVisibility()
            for frame in range(4):widget.go_to_frame(frame)
            widget.view_aspect.setCurrentIndex(2)
            widget.view_spacing_inputs[2].setValue(0.44)
            widget.apply_spacing_button.click()
            assert preview.GetTransformNodeID() == session.volume.GetTransformNodeID()
            widget.temporary_fill_button.click()
            assert session.fill_preview is None
            assert session.doctor.GetDisplayNode().GetVisibility()
            assert abs(session.doctor.GetDisplayNode().GetOpacity2DFill()-0.55) < 1e-8
            assert slicer.mrmlScene.GetNumberOfNodes() == count
        widget.temporary_fill_button.click()
        previous_preview = session.fill_preview
        assert widget.open_view(image_path)
        assert previous_preview.GetScene() is None
        assert not widget.readonly_display_controls.enabled
        assert not widget.temporary_fill_button.checked
        assert {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()} == before
        widget.detach();widget.session.close()
    print('TEMPORARY FILL PASSED')


try:
    run()
except Exception:
    traceback.print_exc()
    slicer.util.exit(1)
else:
    slicer.util.exit(0)
