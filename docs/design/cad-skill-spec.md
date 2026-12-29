# Specification: `/cad` Parametric 3D Part Design & Printability Skill

Status: approved
Date: 2026-11-09

## 1. Objective

Enable AI coding agents in `creative-stack` to design dimensionally accurate, mechanical 3D parts from natural-language requirements and export **slicer-ready `.stl` and `.3mf` meshes** alongside **parametric `.step` B-rep solids** and **`/render3d` visual previews**, gated by deterministic printability checks before the user opens a GUI slicer.

## 2. Official Source Grounding

- **`build123d` (Apache-2.0, OpenCASCADE / OCCT kernel, PyPI `build123d>=0.9`):**
  - Algebraic & builder API (`BuildPart`, `BuildSketch`, `BuildLine`, `Box`, `Cylinder`, `CounterBoreHole`, `CounterSinkHole`, `fillet`, `chamfer`, `extrude`, `Locations`, `GridLocations`, `PolarLocations`, `Pos`, `Rot`, `Axis`, `Plane`).
  - Standard B-rep & STL exporters (`build123d.exporters3d` / top-level):
    - `export_step(to_export: Shape, file_path: PathLike | str)`
    - `export_stl(to_export: Shape, file_path: PathLike | str, tolerance: float = 1e-3, angular_tolerance: float = 0.1, ascii_format: bool = False)`
    - `import_step(filename: PathLike | str) -> Compound`
    - `import_stl(file_name: PathLike | str) -> Face | Shell | Solid`
  - Lib3MF exporter/importer (`build123d.mesher.Mesher`):
    - `mesher = Mesher(unit=Unit.MM)`
    - `mesher.add_shape(shape, linear_deflection=0.01, angular_deflection=0.1)`
    - `mesher.write(path)` / `mesher.read(path)`
  - Topology & B-rep inspection on `Shape`:
    - `shape.is_valid` (OCCT `BRepCheck_Analyzer`)
    - `shape.solids()` (list of connected `Solid` topologies)
    - `shape.bounding_box()` (`min.X/Y/Z`, `max.X/Y/Z`, `size.X/Y/Z` in `mm`)
    - `shape.volume` (`mm³`)
- **FreeCAD Headless CLI (`LGPL-2.0`, optional desktop bridge):**
  - macOS binary inside bundle: `/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd`
  - Linux binaries: `/usr/bin/freecadcmd`, `/usr/local/bin/freecadcmd`, `/var/lib/flatpak/exports/bin/org.freecad.FreeCAD`
  - Invoked via `exec` wrapper `~/.local/bin/freecadcmd script.py` for `.fcstd` document conversion (`FreeCAD.openDocument(...)`, `Part.export(...)`, `Mesh.export(...)`).

## 3. Tooling & Environment Boundaries

- **Primary engine (`.venv` SDK/CLI):** `build123d>=0.9` added to `requirements.txt` (prebuilt `cadquery-ocp` wheels on macOS `arm64` and Linux `x86_64`/`aarch64` under Python 3.13). Works on `--headless` and `--skip-heavy` machines with zero GUI app installed.
- **Optional GUI CAD bridge (`manifest.json` + `hostenv.py` + `install_bridges.py`):**
  - Package `freecad` in `apps` group (`brew: "freecad"`, `cask: true`, `arch: "freecad"`, `debian: "freecad"`, `gui: true`, `optional: true`, `heavy: true`, `provides: ["freecad", "freecadcmd"]`).
  - Bridge `freecadcmd` in `hostenv.APP_BRIDGES` and `install_bridges.BRIDGE_NAMES` (`exec` wrapper on macOS so bundle plug-ins resolve).
- **Zero ambient MCP assumptions:** No global or project MCP server is required. All CAD generation, mesh verification, conversion, and `/render3d` rendering run via deterministic CLI scripts.

## 4. Explicit Non-Goals

- **No CLI G-code slicing:** `/cad` stops at verified `.stl`, `.3mf`, and `.step` files plus a printability JSON/console report. Slicing (`.gcode`, printer profiles, support trees, infill patterns) stays in the user's GUI slicer (OrcaSlicer, PrusaSlicer, Bambu Studio, Cura).
- **No custom declarative CSG DSL:** Parts are authored as concise Python modules (`def build(params: dict)`) with an optional `params.json` file rather than a restricted JSON geometry language.
- **No FEA / structural simulation (`ccx`/`gmsh`) or CAM toolpaths** in v1.
- **No mandatory FreeCAD dependency** for designing or verifying parts (`freecadcmd` is only required when reading `.fcstd` FreeCAD native project files).

## 5. Architecture & Component Contracts

```text
skills/cad/
├── SKILL.md
└── scripts/
    ├── cadlib.py     # Pure-Python STL parser, manifold/component/overhang/bed-contact math + hostenv wiring
    ├── build.py      # Execute part.py + params.json -> bed-align -> .stl + .3mf + .step + check + /render3d preview
    ├── check.py      # Standalone printability & manifold verifier for .stl / .3mf / .step -> report JSON + exit code
    └── convert.py    # Convert .step / .iges / .fcstd -> .stl / .3mf / .step (build123d + freecadcmd fallback)
```

### 5.1 `cadlib.py` (Pure Mesh & Printability Kernel)
- Imports `scripts/` onto `sys.path` before importing `hostenv` (preserving `AGENTS.md` standalone script invariant).
- `parse_stl(data: bytes) -> list[tuple[Vec3, Vec3, Vec3]]`: Reads both binary and ASCII STL files using Python stdlib (`struct`) with quantized vertex welding (`1e-4 mm` grid) so `tests/test_pure.py` tests every mesh invariant without C extensions.
- `analyze_mesh(triangles, bed_size=(256.0, 256.0, 256.0), max_overhang_deg=45.0, bed_tol=0.05) -> dict`:
  - **`watertight` (`bool`)**: Every undirected edge appears in an even number of faces (`boundary_edges == 0`) and `non_manifold_edges == 0` (each directed half-edge used at most once, undirected edge count == 2).
  - **`components` (`int`)**: Connected triangle components via union-find / BFS across shared edges (detects floating detached bosses/tabs).
  - **`bbox_mm` (`dict`)**: `min`, `max`, `size` (`x`, `y`, `z` in `mm`), `fits_bed` (`size.x <= bed_x` and `size.y <= bed_y` and `size.z <= bed_z`), `unit_warning` (warns if `max(size) < 1.0` mm or `> 1000.0` mm).
  - **`volume_cm3` (`float`)** & **`area_mm2` (`float`)**: Signed tetrahedral mesh volume (`mm³ / 1000`) and total surface area; flags negative signed volume (inverted normals).
  - **`bed_contact_mm2` (`float`)**: Area of downward-facing triangles (`normal.z < -0.98`) lying within `bed_tol` of `min_z`. Warns when `bed_contact_mm2 < 4.0`.
  - **`overhang` (`dict`)**: Area (`mm²`) and fraction (`0..1`) of downward-facing non-bed triangles (`z > min_z + bed_tol`) whose angle from the vertical build axis exceeds `max_overhang_deg`, computed as `overhang_from_vertical_deg = degrees(atan2(-normal.z, hypot(normal.x, normal.y)))` (`0°` for vertical walls, `45°` for a 45° overhang, `90°` for a flat mid-air bridge). Faces with `normal.z < 0` and `overhang_from_vertical_deg > max_overhang_deg` are counted as steep overhangs requiring supports or chamfers.

### 5.2 `build.py` (Parametric Part Runner)
- **CLI:**
  ```bash
  .venv/bin/python skills/cad/scripts/build.py \
    -s out/bracket/part.py \
    [--params out/bracket/params.json] \
    [--set wall_mm=3.0] \
    -o out/bracket/bracket \
    [--formats stl,3mf,step] \
    [--keep-z] \
    [--expected-parts 1] \
    [--bed 256x256x256] \
    [--preview out/bracket/preview.png]
  ```
- **Contract for `<part>.py`:**
  - Defines `DEFAULT_PARAMS: dict` (optional) and `def build(params: dict) -> Shape` (or sets a module-level `result` / `part` `Shape`).
  - Unless `--keep-z` is passed, `build.py` translates the shape along `Z` so `bbox.min.Z == 0.0` and centres `X, Y` around `(0, 0)`.
  - Checks `shape.is_valid` on the B-rep solid before meshing.
  - Writes `<stem>.stl`, `<stem>.3mf`, `<stem>.step`, and `<stem>.report.json`.
  - Runs `analyze_mesh` on the exported `.stl`; exits `1` if non-watertight, inverted normals, or `components != --expected-parts` (unless `--allow-multipart`).
  - When `--preview <png>` is passed and `blender` is available, calls `skills/render3d/scripts/render.py -i <stem>.stl -o <png> --view iso --samples 48` so the agent inspects the rendered geometry visually.

### 5.3 `check.py` (Standalone Printability Verifier)
- **CLI:**
  ```bash
  .venv/bin/python skills/cad/scripts/check.py \
    -i out/bracket/bracket.stl \
    [--bed 256x256x256] \
    [--expected-parts 1] \
    [--max-overhang 45] \
    [--json out/bracket/report.json]
  ```
- Accepts `.stl` (runs pure stdlib parser directly), or `.3mf` / `.step` (loads via `build123d` and tessellates to temporary STL).
- Exits `0` when watertight, positive volume, fits bed, and `components == expected_parts`; exits `1` on hard printability failures, printing actionable repair advice (e.g., *"2 disconnected solids found — ensure bosses overlap or fuse cleanly with the main body"*).

### 5.4 `convert.py` (CAD Interchange Bridge)
- **CLI:**
  ```bash
  .venv/bin/python skills/cad/scripts/convert.py -i enclosure.step -o out/enclosure.stl
  .venv/bin/python skills/cad/scripts/convert.py -i housing.fcstd -o out/housing.step
  ```
- Uses `build123d` (`import_step` / `export_stl` / `Mesher` / `export_step`) for `.step`/`.stp`/`.stl`/`.3mf`, and invokes `~/.local/bin/freecadcmd` with an inline conversion snippet when input or output is `.fcstd` / `.iges`.

## 6. Acceptance Criteria

- [ ] `skills/cad/SKILL.md` passes `python3 scripts/validate_skills.py` with 0 errors and 0 warnings (`name: cad`, `Trigger via /cad.`, `disable-model-invocation: true`, all four required headings, no hardcoded user paths).
- [ ] `tests/test_pure.py` stays 100% stdlib-only and verifies:
  - Binary & ASCII STL parsing.
  - Watertight closed box (`watertight=True`, `boundary_edges=0`, `components=1`, `volume_cm3` exact, `bed_contact_mm2` exact).
  - Open mesh with missing face (`watertight=False`, `boundary_edges == 3`).
  - Disconnected two-body STL (`components == 2`).
  - Overhang angle calculation (`0°` vertical wall = 0 overhang; `60°` overhang > `45°` flagged; `Z = min_z` bed face excluded from overhangs).
  - Unit/bed warnings (`< 1 mm` tiny mesh warning; `> 256 mm` bed overflow).
- [ ] `packages/manifest.json` includes `freecad` (`optional: true`, `heavy: true`, `gui: true`), `Brewfile` is regenerated cleanly, `hostenv.APP_BRIDGES` + `install_bridges.BRIDGE_NAMES` include `freecadcmd`, and `doctor.py` checks `build123d` / `freecadcmd`.
- [ ] End-to-end verification builds a parametric M3 mounting bracket with counterbored holes and 45° print chamfers into `.stl` + `.3mf` + `.step`, passes `check.py` (`watertight: true`, `components: 1`, `bed_contact_mm2 > 0`), and renders an isometric PNG preview via `/render3d`.
