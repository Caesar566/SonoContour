"""Three orthogonal display views with independent integer voxel navigation."""
import numpy as np
import slicer
import vtk
from .runtime import matrix_array


class ReadOnlyViews:
    NAMES = ('Red','Yellow','Green')
    AXES = (2,0,1)
    LABELS = ('I / Sagittal','J / Coronal','K / 原始帧')
    LAYOUT = 1501

    def __init__(self, widget):
        self.widget = widget
        self.session = widget.session
        self.busy = False
        self.observers = []
        self.wheels = {}
        self.active = 'Red'
        self.axes = dict(zip(self.NAMES,self.AXES))
        if not hasattr(self.session,'view_indices'):
            center = (np.array(self.session.shape[::-1])-1)/2
            self.session.view_indices = {name:center.copy() for name in self.NAMES}
            self.session.view_indices['Red'][2] = 0
        self.positions = self.session.view_indices
        manager = slicer.app.layoutManager()
        layout = manager.layoutLogic().GetLayoutNode()
        if not layout.IsLayoutDescription(self.LAYOUT):
            xml = '<layout type="horizontal">'
            for name, orientation in zip(self.NAMES,('Axial','Sagittal','Coronal')):
                xml += ('<item><view class="vtkMRMLSliceNode" singletontag="'+name+'">'
                        '<property name="orientation" action="default">'+orientation+'</property>'
                        '<property name="viewlabel" action="default">'+name[0]+'</property>'
                        '</view></item>')
            layout.AddLayoutDescription(self.LAYOUT,xml+'</layout>')
        manager.setLayout(self.LAYOUT)
        self.views = {name:manager.sliceWidget(name) for name in self.NAMES}
        for name, view in self.views.items():
            self.widget.style_annotation(view.sliceView().cornerAnnotation())
            view.sliceController().setVisible(True)
            view.sliceController().setToolTip('原生切片条显示世界坐标位置（mm），不是整数帧号；等体素模式不是实际尺寸。')
            view.sliceLogic().GetSliceCompositeNode().SetBackgroundVolumeID(self.session.volume.GetID())
        self.configure()
        for name, view in self.views.items():
            node = view.mrmlSliceNode()
            callback = lambda caller,event,key=name:self.slice_changed(key)
            self.observers.append((node,node.AddObserver(vtk.vtkCommand.ModifiedEvent,callback)))
            interactor = view.sliceView().interactor()
            callback = lambda caller,event,key=name:self.activate(key) if self.widget._active else None
            for event in ('EnterEvent','LeftButtonPressEvent'):
                self.observers.append((interactor,interactor.AddObserver(event,callback,10)))
            callback = lambda caller,event,key=name:self.wheel(caller,event,key)
            for event in ('MouseWheelForwardEvent','MouseWheelBackwardEvent'):
                tag = interactor.AddObserver(event,callback,10)
                self.wheels[(name,event)] = tag
                self.observers.append((interactor,tag))
        self.session.set_doctor_visibility(widget.doctor_visible.checked)
        self.activate('Red')

    def close(self):
        for obj, tag in self.observers:
            obj.RemoveObserver(tag)
        self.observers.clear()
        for view in self.views.values():
            annotation = view.sliceView().cornerAnnotation()
            annotation.SetText(vtk.vtkCornerAnnotation.UpperLeft,'')
            annotation.SetText(vtk.vtkCornerAnnotation.UpperRight,'')
            view.sliceView().scheduleRender()

    def configure(self):
        self.busy = True
        try:
            matrix = self.session.view_matrix()
            basis = matrix_array(matrix)[:3,:3]
            basis /= np.linalg.norm(basis,axis=0)
            for name, view in self.views.items():
                axis = self.axes[name]
                transverse = 1 if axis == 0 else 0
                point = matrix.MultiplyPoint((*self.positions[name],1))
                node = view.mrmlSliceNode()
                node.SetSliceToRASByNTP(*(list(basis[:,axis])+list(basis[:,transverse])+list(point[:3])+[0]))
                orientation = node.GetSliceToRAS()
                for row in range(3):
                    for col in (1,2):
                        orientation.SetElement(row,col,-orientation.GetElement(row,col))
                if axis == 0:
                    # Rotate displayed content clockwise: old screen-right
                    # becomes screen-down; the slice normal is unchanged.
                    right = [orientation.GetElement(row,0) for row in range(3)]
                    up = [orientation.GetElement(row,1) for row in range(3)]
                    for row in range(3):
                        orientation.SetElement(row,0,up[row])
                        orientation.SetElement(row,1,-right[row])
                node.UpdateMatrices()
                view.sliceLogic().FitSliceToAll()
        finally:
            self.busy = False

    def apply_geometry(self, equal, ratio, spacing=None):
        self.busy = True
        try:
            self.session.set_view_geometry(equal,ratio,spacing)
        finally:
            self.busy = False
        self.configure()
        self.activate(self.active)

    def view_axis(self, name):
        matrix = matrix_array(self.session.view_matrix())[:3,:3]
        basis = matrix/np.linalg.norm(matrix,axis=0)
        node = self.views[name].mrmlSliceNode()
        normal = np.array([node.GetSliceToRAS().GetElement(i,2) for i in range(3)])
        scores = np.abs(basis.T @ normal)
        axis = int(scores.argmax())
        return axis if scores[axis] > 0.9999 else None

    def activate(self, name):
        if self.busy:
            return
        self.active = name
        self.widget.slice_widget = self.views[name]
        combo = self.widget.view_direction
        old = combo.blockSignals(True)
        combo.setCurrentIndex(self.NAMES.index(name))
        combo.blockSignals(old)
        self.sync_controls()

    def slice_changed(self, name):
        if self.busy or not self.widget._active:
            return
        axis = self.view_axis(name)
        if axis is not None:
            self.axes[name] = axis
            inverse = vtk.vtkMatrix4x4()
            vtk.vtkMatrix4x4.Invert(self.session.view_matrix(),inverse)
            plane = self.views[name].mrmlSliceNode().GetSliceToRAS()
            point = tuple(plane.GetElement(i,3) for i in range(3))+(1,)
            index = np.array(inverse.MultiplyPoint(point)[:3])
            dimensions = np.array(self.session.shape[::-1])
            self.positions[name] = np.clip(index,0,dimensions-1)
        self.activate(name)
        # Snap only axis-aligned views to integer voxel planes.
        if axis is not None:
            self.go_to(round(self.positions[name][axis]))

    def sync_controls(self):
        widget = self.widget
        axis = self.view_axis(self.active)
        widget._updating = True
        try:
            for index,name in enumerate(self.NAMES):
                current_axis = self.view_axis(name)
                label = self.LABELS[current_axis] if current_axis is not None else '斜切面'
                widget.view_direction.setItemText(index,label+'（'+name+'）')
            for control in (widget.frame_spin,widget.frame_slider,widget.previous_frame,widget.next_frame):
                control.enabled = axis is not None
            if axis is not None:
                count = self.session.shape[2-axis]
                index = max(0,min(round(self.positions[self.active][axis]),count-1))
                widget._frame = index
                widget.frame_spin.setPrefix(self.LABELS[axis]+' 索引 ')
                widget.frame_spin.setRange(0,count-1)
                widget.frame_slider.setRange(0,count-1)
                widget.frame_spin.setValue(index)
                widget.frame_slider.setValue(index)
                widget.frame_label.text = f'{self.LABELS[axis]} · 切片索引 {index} · 第 {index+1}/{count} 张\n只读查看'
                if axis == 2 and index in self.session.doctor_frames:
                    widget.frame_label.text += ' · 分割非空帧'
            else:
                widget.frame_label.text = '斜切面 · 请使用原生毫米位置条，或重新选择三方向查看\n只读查看'
        finally:
            widget._updating = False
        title = self.session.case.uid
        if len(title)>48:
            title = title[:22]+'…'+title[-22:]
        for name,view in self.views.items():
            annotation = view.sliceView().cornerAnnotation()
            annotation.SetMaximumFontSize(16)
            annotation.SetText(vtk.vtkCornerAnnotation.UpperLeft,title+'\n'+('▶ ' if name == self.active else '')+self.LABELS[self.axes[name]])
            annotation.SetText(vtk.vtkCornerAnnotation.UpperRight,'显示比例调整，非真实尺寸' if self.session.view_equal or self.session.view_spacing is not None else '原始比例 · 位置单位 mm')
            view.sliceView().scheduleRender()

    def go_to(self, index):
        axis = self.view_axis(self.active)
        if axis is None or self.busy:
            return
        name = self.active
        self.positions[name][axis] = max(0,min(int(index),self.session.shape[2-axis]-1))
        point = self.session.view_matrix().MultiplyPoint((*self.positions[name],1))
        plane = self.views[name].mrmlSliceNode().GetSliceToRAS()
        offset = sum(point[i]*plane.GetElement(i,2) for i in range(3))
        self.busy = True
        try:
            self.views[name].sliceLogic().SetSliceOffset(offset)
        finally:
            self.busy = False
        self.sync_controls()

    def wheel(self, interactor, event, name):
        if not self.widget._active or interactor.GetControlKey() or interactor.GetShiftKey() or interactor.GetAltKey():
            return
        self.activate(name)
        if self.view_axis(name) is None:
            return
        self.go_to(self.widget._frame+(1 if event == 'MouseWheelForwardEvent' else -1))
        interactor.GetCommand(self.wheels[(name,event)]).SetAbortFlag(1)
