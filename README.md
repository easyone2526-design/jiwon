# TexUV Tidy

A small, dependency-free Blender **4.x** add-on that cleans up the parts of asset prep nobody enjoys: inconsistent UV map names, textures named `Material.001 Base Color.png`, and images whose files quietly disappeared.

It lives in the 3D Viewport sidebar (`N` panel) and reports everything it did in a scrollable, copyable list — no side windows, no external tools, no network access.

```
3D Viewport  →  N  →  TexUV Tidy
```

## Features

### 1. UV Map Unification
- Renames each mesh's **primary** UV map to one name — `UVMap` by default, configurable.
- Picks the sensible survivor automatically: a non-empty map already using the target name, otherwise the non-empty active/render map, otherwise the first non-empty map. Empty maps never win over real data.
- Optional **Remove Extra UV Maps**: deletes every other UV map on the object, so exporters and bake tools stop producing `UVChannel_1`, `UVMap.001`, `LightmapUV` clutter.
- Optional **Create Missing UV Map**: gives meshes with no UV data an empty map with the target name.
- Sets the kept map as active + active-render so it is the one that exports.
- Works on the selection, or on every mesh in the scene (**All Mesh Objects**).

### 2. Remove Empty / Duplicate UV Maps
- Deletes UV maps whose coordinates are still all `(0, 0)` — the leftovers of "New UV Map" without an unwrap.
- Deletes UV maps that are **exact duplicates** of an earlier map on the same mesh (same loop count, same coordinates).
- **Keep Active UV Map** and **Keep At Least One** protect you from stripping the only map a mesh has.

### 3. Unreal-ready Texture Naming & Missing Path Check
- Walks each material's shader graph from every Image Texture node to the socket it feeds, then renames the image data-block to:

  | Feeds                                    | Suffix | Example              |
  | ---------------------------------------- | ------ | -------------------- |
  | Principled **Base Color**                | `BC`   | `T_Wood_Planks_BC`   |
  | **Normal Map** node / Normal input        | `N`    | `T_Wood_Planks_N`    |
  | **Separate Color** node (packed R/M/AO)  | `ORM`  | `T_Wood_Planks_ORM`  |
  | Principled **Roughness**                 | `R`    | `T_Wood_Planks_R`    |
  | Principled **Metallic**                  | `M`    | `T_Wood_Planks_M`    |
  | Principled **Emission Color**            | `E`    | `T_Wood_Planks_E`    |

- Traces through harmless in-between nodes (Mix, Gamma, Hue/Saturation, Bright/Contrast, Invert, Map Range, Combine Color), so a tinted base color still resolves to `BC`.
- Already-correct names are left alone; images that look like `T_..._XX` but belong to another material can be normalized (**Normalize Existing Names**).
- Name collisions are resolved with Blender's `.001` suffix instead of silently overwriting another image.
- **Dry Run (Preview Only)** shows the full rename list without touching a single data-block.
- **Check Image Paths** lists every external image that is *not* packed and whose file is missing on disk (or has no path at all), plus unused images. Packed images and generated images are skipped.

### 4. Purge Unused Data
- Removes **Image** and **Material** data-blocks with `users == 0`.
- Skips images kept by a fake user, plus `Render Result` / `Viewer Node`.
- Reports exactly what was removed, and anything it could not remove.

All destructive operators use Blender's undo stack (`REGISTER | UNDO`), and all of them run in Object Mode only — the add-on refuses to edit mesh data while you are in Edit Mode.

## Installation

Requires **Blender 4.0 or newer** (written against the 4.x Python API).

1. Download `texuv-tidy.zip`.
2. In Blender: **Edit → Preferences → Add-ons**.
3. Click the gear / arrow at the top right → **Install from Disk...** (Blender 4.2+ Extension panel: **Install from Disk...** also accepts this zip).
4. Select `texuv-tidy.zip`, then enable the checkbox next to **TexUV Tidy**.

Do **not** unzip the archive into `scripts/addons` manually unless you prefer that workflow — the zip is already laid out as `texuv-tidy/__init__.py`, so Blender installs it correctly as-is.

## Usage

1. Select the meshes you want to clean (or enable **All Mesh Objects** to process the whole scene).
2. Open the sidebar with `N` and pick the **TexUV Tidy** tab.
3. Press the button you need:

   | Button                          | What happens                                                        |
   | ------------------------------- | ------------------------------------------------------------------- |
   | **Unify UV Maps**               | Renames the primary UV map, optionally removes the extra ones        |
   | **Remove Empty / Duplicate UVs**| Drops zeroed and duplicated UV maps                                  |
   | **Rename Textures (Unreal)**    | Renames images to `T_<Material>_<Suffix>`                            |
   | **Check Image Paths**           | Lists missing files, empty paths, packed and unused images           |
   | **Purge Unused Data**           | Deletes unused Image / Material data-blocks                          |

4. Read the result in the **Report** sub-panel — **Copy Report** puts the full text on the clipboard, **Save Report To Text Block** writes it into the `.blend` as `TexUV_Tidy_Report.txt`.

Options live in the **UV Maps**, **Texture Naming** and **Purge** sub-panels and are saved with the `.blend` file, so a project keeps its own conventions.

## Notes and intentional behaviour

- **Names only.** The add-on never touches image pixels, UV coordinates, node links, materials assignments or file paths. It renames data-blocks and removes UV maps / unused data-blocks you asked it to remove.
- **Extensions are dropped from image names** on rename (`brick_BC.png` → `T_Brick_BC`); the file on disk keeps its name, only the Blender data-block changes. Unreal's texture naming works on the asset name, so this is deliberate.
- **Roles are decided by wiring, not by filename.** A texture plugged into Roughness is `_R`, whatever it was called before. If an image is not connected to a recognised socket it is listed as skipped instead of being guessed at.
- **One image, one name.** When a single image feeds several sockets, the first recognised socket in the graph decides its name.
- Reports are capped at 400 lines in the panel; the clipboard copy contains the same text.

## License

MIT — see [LICENSE](LICENSE).

Bug reports, ideas and pull requests are welcome in the issue tracker.
