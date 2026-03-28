@echo off
REM ============================================================
REM Cynosure — llama-server launcher
REM
REM This replaces Ollama with the raw llama.cpp server for ~20%
REM faster token generation and ~0.6GB less VRAM overhead.
REM
REM SETUP STEPS:
REM   1. Download llama-server from GitHub releases:
REM      https://github.com/ggml-org/llama.cpp/releases
REM      Get: llama-<build>-bin-win-cuda-x64.zip
REM      Also: cudart-llama-bin-win-cuda-<same-ver>-x64.zip
REM      Extract both ZIPs into C:\llama-server\
REM
REM   2. Download Qwen3.5-9B GGUF model (Q4_K_M):
REM      https://huggingface.co/bartowski/Qwen3-8B-GGUF
REM      (Qwen3 8B is the same family as Qwen3.5 9B — use whichever fits)
REM      Save to: C:\models\qwen3-8b-q4_k_m.gguf
REM
REM   3. In config.yaml, change:
REM      llm:
REM        base_url: http://localhost:8080   <-- was 11434 (Ollama)
REM
REM   4. Stop Ollama first (it also uses port 11434 and competes for VRAM):
REM      taskkill /IM ollama.exe /F
REM
REM   5. Run this script, then start main.py as usual.
REM ============================================================

set MODEL=C:\models\Qwen3.5-9B-Q4_K_M.gguf
set LLAMA_SERVER=C:\llama-server\llama-server.exe

if not exist "%MODEL%" (
    echo ERROR: Model not found at %MODEL%
    echo Download from: https://huggingface.co/bartowski/Qwen3-8B-GGUF
    pause
    exit /b 1
)

if not exist "%LLAMA_SERVER%" (
    echo ERROR: llama-server.exe not found at %LLAMA_SERVER%
    echo Download from: https://github.com/ggml-org/llama.cpp/releases
    pause
    exit /b 1
)

echo Starting llama-server with Qwen3 8B Q4_K_M on RTX 4070...
echo Model: %MODEL%
echo API endpoint: http://localhost:8080/v1

"%LLAMA_SERVER%" ^
  --model "%MODEL%" ^
  --n-gpu-layers 99 ^
  --ctx-size 12288 ^
  --host 0.0.0.0 ^
  --port 8080 ^
  --parallel 1 ^
  --flash-attn on ^
  --no-mmap

REM Flags explained:
REM   -ngl 99        = offload all layers to GPU (RTX 4070)
REM   -c 8192        = context window (fits in 8GB with Q4_K_M)
REM   --parallel 1   = single user — no batching overhead
REM   --flash-attn on = FlashAttention (faster on Ampere/Ada)
REM   --no-mmap      = avoids Windows file mapping issues

pause
