# Spine-Resize

Online utility that resizes Spine skeletons so the **first frame fits a target square** (default **300×300**) while keeping **bone scale = 1** everywhere.

Geometry (bone positions, lengths, attachment sizes, mesh vertices, animation translate keys) and images are scaled together. Existing non-1 scales can be **baked** into geometry — useful when a character root has `scale ≈ 0.24` and IK starts breaking under a shared root with multiple characters.

## Features

- Pure browser — files never leave your machine
- Drag-and-drop ZIP (or individual files)
- Supports: `*.json`, `*.skel`, `*.spine`, `*.atlas`, images, nested ZIPs
- Target size configurable
- Bake non-1 scales (recommended for IK)
- Center result around origin
- Keep aspect ratio (fit inside square)
- Black UI with smooth transitions

## Usage

1. Open https://spineanimator.github.io/Spine-Resize/
2. Drop a ZIP that contains the Spine JSON export + images (and optionally `.atlas`)
3. Set target size (300 by default)
4. Click **Resize**

For a project already open in Spine Editor, install the Bridge without a terminal: [Windows installer](https://github.com/SpineAnimator/Spine-Resize/releases/download/spine-mask-bridge-v1/Spine-Mask-Bridge-Windows.exe), [macOS installer](https://github.com/SpineAnimator/Spine-Resize/releases/download/spine-mask-bridge-v1/Spine-Mask-Bridge-macOS.zip), or [Linux installer](https://github.com/SpineAnimator/Spine-Resize/releases/download/spine-mask-bridge-v1/Spine-Mask-Bridge-Linux.tar.gz). Open the dedicated browser and click **with Spine**. Save the project in Spine before importing; the bridge reads the saved project and its referenced images.

The resulting ZIP contains the scaled JSON, resized PNGs and (if present) a scaled atlas. When using the Bridge, a copy is also saved under **SpineResizeResults/** beside the original project.

## Why bake scale?

When many characters live under one root and you switch them by visibility / skin, a non-1 scale on a character bone interacts badly with IK constraints. Baking the scale into local translations, bone lengths and attachment sizes leaves every `scaleX/Y = 1`, so IK stays stable.

## Limitations

- `.json`, binary `.skel` (Spine 4.2/4.3) and editor `.spine` are rewritten in the browser.
- `.skel` roundtrip at factor 1 is byte-identical. Bake pushes a bone's scale into children and attachments, then sets that bone's scale to 1. A bone's own scale does not move its x/y.
- `.spine` is raw deflate plus a 20-byte footer (`02 0b 02 0b`, compressed length at byte 4). Bone x/y/length, region size, mesh vertices and animation translate keys scale. Translate is found from the timeline header `84 01 01 01 01`, not from a bare `01 01` scan. Rotate and scale keys are left alone. The parent index inside `.spine` is still unknown, so non-uniform scale is not baked there. Drop a `.skel` or `.json` with it and they share one factor.
- Atlas region lines are indented. `xy`, `size`, `orig`, `offset`, and the four numbers in Spine 4 `bounds` / `offsets` / `split` / `pad`, scale with the image. A file named `.atlas.txt` is an atlas. `rotate` and `index` are not distances.
- Unity binary exports named `.skel.bytes` are resized the same way as `.skel`. The filename is kept. A plain `.bytes` file is copied through.
- JSON 4.3 constraint distances follow the runtime loader: transform `x`/`y` (and x/y property offsets), physics `limit`, and path spacing in `length` or `fixed` mode. Physics `x`/`y` are influence, not positions, so they are not scaled. `referenceScale` is not scaled.
- The box is the setup pose. A later animation frame can stick out of the square.

## License

MIT · [SpineAnimator](https://github.com/SpineAnimator)

## SYMBIOTYC Cloud — Documentation & Integration

### Canonical Documentation
- [Public API Wiki](https://github.com/SYMBIOTYC/CLOUD)
- [Public Site](https://symbiotyc.github.io/CLOUD/)

### Component Documentation
- Public component-specific Spine-Resize sector Wiki page: **UNMAPPED** — the verified Spine-Resize technical audit is access-controlled; no public-safe sector page was verified.
- Remediation owner: SpineAnimator product documentation
- Remediation: publish or identify a public-safe Spine tooling sector page before marking this component compliant.

### Ownership
- Browser-local skeleton resize utility and bridge: this repository
- Platform contracts: SYMBIOTYC/CLOUD
- Cross-project inventory: SYMBIOTYC/Ecosystem-Registry
