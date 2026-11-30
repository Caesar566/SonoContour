"""Anisotropic/rotated synthetic data and optional read-only real sample."""
import hashlib
import os
from pathlib import Path
import tempfile
import traceback
import numpy as np
import slicer
import vtk
from BreastContourLib.runtime import matrix_array, remove_node


def digest(path):
    result = hashlib.sha256()
    with open(path,'rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):
            result.update(block)
    return result.hexdigest()


def verify(widget, image, segmentation):
    before = {p:digest(p) for p in (image,segmentation)}
    assert widget.open_view(image,segmentation)
    widget.enter()
    session = widget.session
    viewer = widget._readonly_views
    original = vtk.vtkMatrix4x4()
    session.volume.GetIJKToRASMatrix(original)
    original = matrix_array(original)
    array_hash = hashlib.sha256(slicer.util.arrayFromVolume(session.volume)).hexdigest()
    assert session.view_preset
    assert slicer.app.layoutManager().layout == slicer.vtkMRMLLayoutNode.SlicerLayoutFourUpView
    np.testing.assert_allclose(np.linalg.norm(matrix_array(session.view_matrix())[:3,:3],axis=0),[0.11,0.11,0.33])
    widget.view_aspect.setCurrentIndex(3)  # Explicit equal-voxel mode is retained.
    spacing = np.linalg.norm(original[:3,:3],axis=0)
    center = np.append((np.array(session.shape[::-1])-1)/2,1)
    np.testing.assert_allclose(np.linalg.norm(matrix_array(session.view_matrix())[:3,:3],axis=0),[spacing[0]]*3)
    np.testing.assert_allclose(matrix_array(session.view_matrix())@center,original@center)
    assert session.volume.GetTransformNodeID() == session.doctor.GetTransformNodeID()
    assert not session.view_transform.GetSaveWithScene()
    # Verify the screen mapping, not just a nominal rotation parameter.
    basis = matrix_array(session.view_matrix())[:3,:3]
    basis /= np.linalg.norm(basis,axis=0)
    for name,axis in zip(viewer.NAMES,viewer.AXES):
        baseline = slicer.vtkMRMLSliceNode()
        transverse = 1 if axis == 0 else 0
        baseline.SetSliceToRASByNTP(*(list(basis[:,axis])+list(basis[:,transverse])+[0,0,0,0]))
        expected = matrix_array(baseline.GetSliceToRAS())[:3,:3]
        expected[:,1:] *= -1
        actual = matrix_array(viewer.views[name].mrmlSliceNode().GetSliceToRAS())[:3,:3]
        if axis == 0:
            # A feature previously at screen-right must now appear below center.
            np.testing.assert_allclose(actual[:,0],expected[:,1],atol=1e-10)
            np.testing.assert_allclose(actual[:,1],-expected[:,0],atol=1e-10)
            np.testing.assert_allclose(actual[:,2],expected[:,2],atol=1e-10)
        else:
            np.testing.assert_allclose(actual,expected,atol=1e-10)
    for name,axis in zip(viewer.NAMES,viewer.AXES):
        viewer.activate(name)
        assert viewer.view_axis(name) == axis
        widget.go_to_frame(-10)
        assert widget._frame == 0
        count = session.shape[2-axis]
        widget.go_to_frame(count+10)
        assert widget._frame == count-1
        widget.go_to_frame(count//2)
        interactor = viewer.views[name].sliceView().interactor()
        interactor.InvokeEvent('MouseWheelBackwardEvent')
        assert widget._frame == max(0,count//2-1)
        interactor.InvokeEvent('MouseWheelForwardEvent')
        assert widget._frame == count//2
        # Native offset bar remains usable and snaps to the right voxel axis.
        point = viewer.positions[name].copy();point[axis] = 1
        world = session.view_matrix().MultiplyPoint((*point,1))
        plane = viewer.views[name].mrmlSliceNode().GetSliceToRAS()
        offset = sum(world[i]*plane.GetElement(i,2) for i in range(3))
        viewer.views[name].sliceLogic().SetSliceOffset(offset)
        assert widget._frame == 1 and widget.frame_spin.value == 1
    positions = {k:v.copy() for k,v in viewer.positions.items()}
    widget.view_ratio.setValue(2)
    np.testing.assert_allclose(np.linalg.norm(matrix_array(session.view_matrix())[:3,:3],axis=0),spacing[0]*np.array([1,1,2]))
    for name in positions:
        np.testing.assert_allclose(viewer.positions[name],positions[name])
    widget.view_aspect.setCurrentIndex(1)
    np.testing.assert_allclose(matrix_array(session.view_matrix()),original,atol=1e-10)
    assert not widget.view_ratio.enabled
    widget.view_aspect.setCurrentIndex(3)
    widget.view_ratio.setValue(1)
    # Absolute per-axis spacing overrides the header, with eight decimals.
    widget.view_aspect.setCurrentIndex(2)
    np.testing.assert_allclose([field.value for field in widget.view_spacing_inputs],[0.11,0.11,0.33],rtol=0,atol=1e-8)
    requested = (0.08550336,0.08550336,0.12)
    previous_display = matrix_array(session.view_matrix()).copy()
    for field,value in zip(widget.view_spacing_inputs,requested):
        field.setValue(value)
    np.testing.assert_array_equal(matrix_array(session.view_matrix()),previous_display)
    widget.apply_spacing_button.click()
    np.testing.assert_allclose(np.linalg.norm(matrix_array(session.view_matrix())[:3,:3],axis=0),requested,rtol=0,atol=1e-10)
    np.testing.assert_allclose(matrix_array(session.view_matrix())@center,original@center)
    for name in positions:
        np.testing.assert_allclose(viewer.positions[name],positions[name])
    stable = matrix_array(session.view_matrix()).copy()
    for invalid in ((0,1,1),(-1,1,1),(float('nan'),1,1),(1,1),(1,1,10001)):
        try:
            session.set_view_geometry(False,1,invalid)
        except ValueError:
            pass
        else:
            raise AssertionError('Invalid spacing accepted')
        np.testing.assert_array_equal(matrix_array(session.view_matrix()),stable)
    widget.view_aspect.setCurrentIndex(1)
    np.testing.assert_allclose(matrix_array(session.view_matrix()),original,atol=1e-10)
    widget.view_aspect.setCurrentIndex(2)
    np.testing.assert_allclose(np.linalg.norm(matrix_array(session.view_matrix())[:3,:3],axis=0),requested,rtol=0,atol=1e-10)
    widget.view_aspect.setCurrentIndex(3)
    # Native orientation selection is not forced back to the original plane.
    viewer.activate('Red')
    viewer.views['Red'].mrmlSliceNode().SetOrientationToSagittal()
    assert viewer.views['Red'].mrmlSliceNode().GetOrientationString() == 'Sagittal'
    viewer.axes['Red'] = 2
    viewer.configure();viewer.activate('Red')
    # Nonempty frame jumps always target K, even when looking at I or J.
    viewer.activate('Green')
    if widget.jump_combo.count > 1:
        target = int(widget.jump_combo.itemData(1))
        widget.jump_selected(1)
        assert viewer.active == 'Red' and viewer.view_axis('Red') == 2
        assert widget._frame == target
    assert hashlib.sha256(slicer.util.arrayFromVolume(session.volume)).hexdigest() == array_hash
    current = vtk.vtkMatrix4x4();session.volume.GetIJKToRASMatrix(current)
    np.testing.assert_array_equal(matrix_array(current),original)
    assert all(digest(p) == value for p,value in before.items())
    widget.detach();session.close()
    assert session.view_transform is None


def run():
    slicer.util.selectModule('BreastContour')
    widget = slicer.modules.breastcontour.widgetRepresentation().self()
    widget.enter()
    with tempfile.TemporaryDirectory(prefix='three-view-') as directory:
        root = Path(directory)
        volume = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLScalarVolumeNode')
        segmentation = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLSegmentationNode')
        try:
            slicer.util.updateVolumeFromArray(volume,np.arange(6*28*40,dtype=np.int16).reshape(6,28,40))
            volume.SetSpacing(0.4,0.7,2.8)
            volume.SetOrigin(10,-20,30)
            rotation = vtk.vtkTransform();rotation.RotateZ(30);rotation.RotateX(20)
            volume.SetIJKToRASDirectionMatrix(rotation.GetMatrix())
            volume.CreateDefaultDisplayNodes()
            segmentation.CreateDefaultDisplayNodes()
            segmentation.SetReferenceImageGeometryParameterFromVolumeNode(volume)
            sid = segmentation.GetSegmentation().AddEmptySegment('lesion','lesion')
            mask = np.zeros((6,28,40),np.uint8);mask[2:4,8:18,12:24] = 1
            slicer.util.updateSegmentBinaryLabelmapFromArray(mask,segmentation,sid,volume)
            image = root/'rotated.nrrd';seg = root/'reference.seg.nrrd'
            assert slicer.util.saveNode(volume,str(image))
            assert slicer.util.saveNode(segmentation,str(seg))
        finally:
            remove_node(segmentation);remove_node(volume)
        verify(widget,image,seg)
        assert set(p.name for p in root.iterdir()) == {'rotated.nrrd','reference.seg.nrrd'}
    sample = os.environ.get('BREAST_CONTOUR_VIEW_SAMPLE')
    if sample:
        root = Path(sample)
        images = list(root.glob('*.dcm'))
        assert len(images) == 1
        verify(widget,images[0],root/'Segmentation.nrrd')
        print('THREE VIEW REAL SAMPLE PASSED (files unchanged)')
    print('THREE VIEW SYNTHETIC PASSED')


try:
    run()
except Exception:
    traceback.print_exc()
    slicer.util.exit(1)
else:
    slicer.util.exit(0)
