# Copyright 2026 Creative Stack Contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Native Blender regression: turntable rotation around the normalized centre.

    blender -b --factory-startup --python-exit-code 1 -t 2 -P tests/render3d_turntable_fixture.py
"""

import importlib.util
import math
import tempfile
from pathlib import Path

import bpy
from mathutils import Quaternion

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "render3d_blender", ROOT / "skills/render3d/scripts/_inblender.py")
render3d = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(render3d)


def make_stl(path, offset):
    render3d.clear_scene()
    bpy.ops.mesh.primitive_cube_add(size=10, location=offset)
    bpy.ops.wm.stl_export(filepath=str(path))


def render_case(root, studio, name, offset):
    model = root / f"{name}.stl"
    make_stl(model, offset)
    prefix = root / f"{name}-"
    configure = render3d.configure_render

    def no_denoising(scene, job):
        # This geometry/alpha check does not need denoising; some distribution
        # builds of Blender omit OpenImageDenoise even for CPU Cycles.
        configure(scene, job)
        scene.cycles.use_denoising = False

    render3d.configure_render = no_denoising
    try:
        render3d.action_render({"studio": str(studio), "model": str(model),
                                "output": str(prefix), "frames": 4,
                                "width": 120, "height": 80, "samples": 1})
    finally:
        render3d.configure_render = configure
    # Evaluate each pose in the real dependency graph after rendering, and
    # check the generated frame itself so a wrong camera cannot hide the bug.
    scene = bpy.context.scene
    subject = bpy.data.objects["Subject"]
    meshes = [obj for obj in subject.children_recursive if obj.type == "MESH"]
    frames = []
    opaque_pixels = []
    orientations = []
    for number in range(1, 5):
        scene.frame_set(number)
        bpy.context.view_layer.update()
        low, _, centre, size = render3d.bounds(meshes)
        frames.append((number, centre.x, centre.y, low.z, size.z))
        orientations.append(meshes[0].matrix_world.to_quaternion())
        image = bpy.data.images.load(str(root / f"{name}-{number:04d}.png"))
        try:
            opaque_pixels.append(sum(a > 0.9 for a in image.pixels[:][3::4]))
        finally:
            bpy.data.images.remove(image)
    print(name, "frames:", frames, "opaque pixels:", opaque_pixels, flush=True)
    for row in frames:
        assert all(math.isclose(v, expected, abs_tol=1e-4)
                   for v, expected in zip(row[1:], (0, 0, 0, 2))), row
    assert all(n > 0 for n in opaque_pixels), (name, opaque_pixels)
    # A frozen model would also stay centered: prove the 90-degree poses
    # advance, then check the unrendered seam at frames + 1.
    first = orientations[0]
    for number, orientation in enumerate(orientations):
        expected = Quaternion((0, 0, 1), number * math.pi / 2) @ first
        assert math.isclose(abs(orientation.dot(expected)), 1.0, abs_tol=1e-5)
    scene.frame_set(5)
    bpy.context.view_layer.update()
    seam = meshes[0].matrix_world.to_quaternion()
    assert math.isclose(abs(seam.dot(first)), 1.0, abs_tol=1e-5)


def main():
    with tempfile.TemporaryDirectory(prefix="render3d-turntable-") as temp:
        root = Path(temp)
        studio = root / "studio.blend"
        render3d.action_build_studio({"output": str(studio), "width": 120,
                                      "height": 80, "samples": 1})
        render_case(root, studio, "centred", (0, 0, 0))
        render_case(root, studio, "offset", (105, 80, 10))
    print("Turntable regression passed", flush=True)


if __name__ == "__main__":
    main()
