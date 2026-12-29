# Declarative DAG: `/cad` Parametric 3D Part Design & Printability Skill

Status: approved
Topology: single-agent | Integrity Mode: development

## Task Graph Table

| ID | Task Name | Mode | Depends On | Inputs | Outputs | Gate | Status |
|---|---|---|---|---|---|---|---|
| T1_DEPS | Manifest, FreeCAD Bridge & Python Requirements | series | none | docs/design/cad-skill-spec.md, packages/manifest.json, requirements.txt | packages/manifest.json, Brewfile, requirements.txt, scripts/hostenv.py, scripts/install_bridges.py, scripts/doctor.py | python3 scripts/packages.py --plan | PASSED |
| T2_KERNEL | TDD Red-Green STL & Printability Kernel | series | T1_DEPS | docs/design/cad-skill-spec.md, tests/test_pure.py | skills/cad/scripts/cadlib.py, tests/test_pure.py | python3 -m unittest discover -s tests | PASSED |
| T3_SCRIPTS | Parametric Build, Check & Convert CLIs | series | T2_KERNEL | skills/cad/scripts/cadlib.py | skills/cad/scripts/build.py, skills/cad/scripts/check.py, skills/cad/scripts/convert.py | python3 skills/cad/scripts/check.py --help && python3 skills/cad/scripts/build.py --help && python3 skills/cad/scripts/convert.py --help | PASSED |
| T4_SKILL_DOCS | Author `/cad` SKILL.md & Update Repo Docs | series | T3_SCRIPTS | skills/cad/scripts/build.py, skills/cad/scripts/check.py, skills/cad/scripts/convert.py | skills/cad/SKILL.md, README.md, docs/USER_GUIDE.md | python3 scripts/validate_skills.py | PASSED |
| T5_SMOKE | Install `build123d` & End-to-End Bracket + Render3D Smoke Verification | series | T4_SKILL_DOCS | skills/cad/SKILL.md, requirements.txt | out/cad-smoke/bracket.stl, out/cad-smoke/bracket.3mf, out/cad-smoke/bracket.step, out/cad-smoke/preview.png | .venv/bin/python skills/cad/scripts/check.py -i out/cad-smoke/bracket.stl | PASSED |

## Live Mermaid Diagram

```mermaid
graph TD
    %% Task Nodes
    T1_DEPS["T1_DEPS<br/>[series] <b>PASSED</b>"]:::status-passed
    T2_KERNEL["T2_KERNEL<br/>[series] <b>PASSED</b>"]:::status-passed
    T3_SCRIPTS["T3_SCRIPTS<br/>[series] <b>PASSED</b>"]:::status-passed
    T4_SKILL_DOCS["T4_SKILL_DOCS<br/>[series] <b>PASSED</b>"]:::status-passed
    T5_SMOKE["T5_SMOKE<br/>[series] <b>PASSED</b>"]:::status-passed

    %% Dependency Edges
    T1_DEPS --> T2_KERNEL
    T2_KERNEL --> T3_SCRIPTS
    T3_SCRIPTS --> T4_SKILL_DOCS
    T4_SKILL_DOCS --> T5_SMOKE

    %% Node Status Styling
    classDef status-pending fill:#2d3748,stroke:#4a5568,color:#cbd5e0;
    classDef status-running fill:#1e3a8a,stroke:#3b82f6,stroke-width:2px,color:#93c5fd;
    classDef status-passed fill:#14532d,stroke:#22c55e,color:#86efac;
    classDef status-blocked fill:#78350f,stroke:#f59e0b,color:#fde68a;
    classDef status-failed fill:#7f1d1d,stroke:#ef4444,stroke-width:2px,color:#fca5a5;
    classDef pending fill:#2d3748,stroke:#4a5568,color:#cbd5e0;
    classDef running fill:#1e3a8a,stroke:#3b82f6,stroke-width:2px,color:#93c5fd;
    classDef passed fill:#14532d,stroke:#22c55e,color:#86efac;
    classDef blocked fill:#78350f,stroke:#f59e0b,color:#fde68a;
    classDef failed fill:#7f1d1d,stroke:#ef4444,stroke-width:2px,color:#fca5a5;
```
