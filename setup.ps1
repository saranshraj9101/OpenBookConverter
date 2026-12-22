python -m venv C:\BookConverter\.venv
C:\BookConverter\.venv\Scripts\python.exe -m pip install --upgrade pip
C:\BookConverter\.venv\Scripts\python.exe -m pip install -r C:\BookConverter\requirements.txt
Write-Host 'Environment ready. Run with C:\BookConverter\.venv\Scripts\python.exe C:\BookConverter\bookconvert.py convert ... --ocr'
