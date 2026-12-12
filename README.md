

Night 2 test run.

https://github.com/user-attachments/assets/26b11657-bb11-4cc9-b423-96648e5b88cf

It died in this run but the AI did win after some tries.

﻿# FNaF 4 Local Vision + Audio AI Agent

A real-time autonomous agent that plays **Five Nights at Freddy's 4** using a local multimodal LLM Tested With (`Qwen4 35B + mmproj` via `llama.cpp` server), shadow-lifted screen capture (`mss`), and Windows WASAPI loopback sub-bass audio detection (`pyaudiowpatch`).

## Features
- **Local Vision + Spatial Navigation:** Uses a top-down bedroom node graph (`CENTER`, `LEFT_DOOR`, `RIGHT_DOOR`, `BED`, `CLOSET`) and illuminated closet inspection to detect Nightmare Foxy.
- **Adaptive WASAPI Loopback Breathing Detection:** Measures sub-bass (`25-250 Hz`) doorway audio against live ambient bedroom noise to trigger zero-latency door slams (`Shift`) when Bonnie or Chica breathes at the door.
- **Safety Kill Switch:** Press `F12` at any time to immediately release all held keys and stop the script.

## Setup
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

1. Start `llama-server` on `http://localhost:8080` with a multimodal vision model (`model: "qwen4-agent"`).
2. Open **Five Nights at Freddy's 4** (`16:9` window) and enter the bedroom.
3. Run:
```powershell
.\.venv\Scripts\python.exe fnaf4_agent.py
```
