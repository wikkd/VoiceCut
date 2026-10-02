@echo off
rem 06:30 wake-to-run: night chain (OCR audit -> LLM review -> training)
"C:\Users\FrostStarInquire\Desktop\VoiceCut\.venv\Scripts\python.exe" "C:\Users\FrostStarInquire\Desktop\VoiceCut\scripts\night_ocr_then_train.py" >> "C:\Users\FrostStarInquire\Desktop\VoiceCut\workdir\logs\night_ocr_then_train.log" 2>&1
