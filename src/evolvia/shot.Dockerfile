# Screenshot sandbox: Microsoft's Playwright image (Chromium + its system libraries) plus the Python package,
# which that image does not ship. Built once with network; screenshots then run with --network none.
FROM mcr.microsoft.com/playwright/python:v1.49.1-noble
RUN pip install --no-cache-dir --break-system-packages playwright==1.49.1
