"""Import unsaved scene snapshots; preserve source pixels, nodes and geometry."""
import traceback
import numpy as np
import qt
import slicer
import vtk
from BreastContourLib.runtime import matrix_array, remove_node


def run():
    slicer.util.selectModule('BreastContour')
    widget = slicer.modules.breastcontour.widgetRepresentation().self()
    widget.enter()
    volume = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLScalarVolumeNode','Unsaved ultrasound')
    segmentation = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLSegmentationNode','Unsaved segmentation')
    transform = slicer.mrmlScene.AddNewNodeByClass('vtkMRMLLinearTransformNode','Source transform')
    try:
        pixels = np.arange(5*24*32,dtype=np.int16).reshape(5,24,32)
        slicer.util.updateVolumeFromArray(volume,pixels)
        volume.SetSpacing(0.1,0.1,1)
        volume.CreateDefaultDisplayNodes()
        segmentation.CreateDefaultDisplayNodes()
        segmentation.SetReferenceImageGeometryParameterFromVolumeNode(volume)
        sid = segmentation.GetSegmentation().AddEmptySegment('lesion','lesion')
        mask = np.zeros(pixels.shape,np.uint8);mask[2,8:18,10:20] = 1
        slicer.util.updateSegmentBinaryLabelmapFromArray(mask,segmentation,sid,volume)
        matrix = vtk.vtkMatrix4x4();matrix.Identity();matrix.SetElement(0,3,13)
        transform.SetMatrixTransformToParent(matrix)
        volume.SetAndObserveTransformNodeID(transform.GetID())
        segmentation.SetAndObserveTransformNodeID(transform.GetID())
        display_before = segmentation.GetDisplayNode().GetVisibility()
        source_matrix = vtk.vtkMatrix4x4();volume.GetIJKToRASMatrix(source_matrix)
        def confirm():
            dialog = slicer.app.activeModalWidget()
            slicer.util.findChild(dialog,'readonlySceneImage').setCurrentNode(volume)
            slicer.util.findChild(dialog,'readonlySceneSegmentation').setCurrentNode(segmentation)
            button = slicer.util.findChild(dialog,'readonlySceneLoad')
            assert button.enabled and button.visible
            button.click()
        qt.QTimer.singleShot(100,confirm)
        widget.choose_scene_view()
        assert widget.session.case is not None and widget.session.read_only
        assert widget.session.view_preset
        assert slicer.app.layoutManager().layout == slicer.vtkMRMLLayoutNode.SlicerLayoutFourUpView
        np.testing.assert_allclose(np.linalg.norm(matrix_array(widget.session.view_matrix())[:3,:3],axis=0),(0.11,0.11,0.33))
        assert widget.session.volume is not volume and widget.session.doctor is not segmentation
        np.testing.assert_array_equal(slicer.util.arrayFromVolume(widget.session.volume),pixels)
        assert widget.session.doctor_frames.tolist() == [2]
        count = slicer.mrmlScene.GetNumberOfNodes()
        for _ in range(2):
            assert widget.open_view(volume,segmentation)
            assert slicer.mrmlScene.GetNumberOfNodes() == count
        # Reimport the current viewer's own nodes without compounding display scaling.
        current = widget.session
        raw = vtk.vtkMatrix4x4();current.volume.GetIJKToRASMatrix(raw)
        assert widget.open_view(current.volume,current.doctor)
        new_raw = vtk.vtkMatrix4x4();widget.session.volume.GetIJKToRASMatrix(new_raw)
        np.testing.assert_allclose(matrix_array(new_raw),matrix_array(raw))
        assert widget.open_view(volume)
        assert widget.session.doctor is None
        widget.detach();widget.session.close()
        assert volume.GetScene() and segmentation.GetScene() and transform.GetScene()
        assert volume.GetTransformNodeID() == transform.GetID()
        assert segmentation.GetTransformNodeID() == transform.GetID()
        assert segmentation.GetDisplayNode().GetVisibility() == display_before
        np.testing.assert_array_equal(slicer.util.arrayFromVolume(volume),pixels)
        new_matrix = vtk.vtkMatrix4x4();volume.GetIJKToRASMatrix(new_matrix)
        np.testing.assert_array_equal(matrix_array(new_matrix),matrix_array(source_matrix))
        np.testing.assert_array_equal(slicer.util.arrayFromSegmentBinaryLabelmap(segmentation,sid,volume),mask)
        assert volume.GetStorageNode() is None and segmentation.GetStorageNode() is None
        print('SCENE VIEW PASSED')
    finally:
        widget.detach();widget.session.close()
        for node in (segmentation,volume,transform):remove_node(node)


try:
    run()
except Exception:
    traceback.print_exc()
    slicer.util.exit(1)
else:
    slicer.util.exit(0)
