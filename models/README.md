# AURORA model weights

`Launch_AURORA.bat` downloads the first two files on first run. All inference
runs locally on the laptop CPU; no cloud service and no internet connection is
needed at runtime.

| File | Used for | Source |
|---|---|---|
| `yolo11n.pt` | Person (human) detection — 80 COCO classes, class 0 | Ultralytics YOLO11n |
| `yolo11n-pose.pt` | Pose keypoints for the *possible weapon aimed at camera* heuristic | Ultralytics YOLO11n-pose |
| your own `*.pt` | Dedicated firearm detection | **you must supply it** |

## Firearm detection needs your own weights

Neither YOLO11n nor YOLO11n-pose contains a firearm class. AURORA therefore:

1. runs the pose-based **aim geometry + wrist signature** heuristic and labels
   its output `POSSIBLE WEAPON AIMED AT THE CAMERA` — a prediction that always
   requires operator verification, never weapon recognition;
2. offers a **dedicated firearm model slot** (Devices → Dedicated firearm model)
   for weights that were actually trained and validated on firearm classes.

To use the slot:

1. Copy validated weights into this folder, e.g. `firearm_yolo11.pt`.
2. Open **Devices**, enter the filename, set the confidence threshold, tick
   *Enable dedicated firearm detection* and press **Apply model settings**.
3. The AI card and the console show the loaded model, its classes and its state.

If the file is missing, AURORA reports `UNAVAILABLE` and never pretends to
detect firearms. If the file contains no firearm-named class (for example
someone selects `yolo11n.pt`), it is rejected with an explicit error for the
same reason.

Detection labels used by AURORA:

- HUMAN DETECTED
- OBJECT DETECTED
- POTENTIAL FIREARM DETECTION
- REQUIRES OPERATOR VERIFICATION

A person is never classified as a threat because a person was detected.

## Licensing

Ultralytics YOLO models are AGPL-3.0. Check the licence of any firearm model you
add: most research weights come with restrictions that matter for deployment.
