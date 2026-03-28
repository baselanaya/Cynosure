#!/usr/bin/env bash
# ============================================================
# Cynosure — First-time setup script (OKX crypto edition)
# Run once: bash setup.sh
# ============================================================

set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

info()    { echo -e "${CYAN}[INFO]${NC} $1"; }
success() { echo -e "${GREEN}[OK]${NC} $1"; }
warn()    { echo -e "${YELLOW}[WARN]${NC} $1"; }
error()   { echo -e "${RED}[ERROR]${NC} $1"; exit 1; }

echo ""
echo "=================================================="
echo "  Cynosure — Local AI Crypto Trading — Setup"
echo "         Powered by OKX"
echo "=================================================="
echo ""

# --- 1. Check Python ---
info "Checking Python..."
python_cmd=""
for cmd in python3.11 python3.12 python3 python; do
    if command -v "$cmd" &>/dev/null; then
        ver=$("$cmd" --version 2>&1 | grep -oP '\d+\.\d+')
        major=$(echo "$ver" | cut -d. -f1)
        minor=$(echo "$ver" | cut -d. -f2)
        if [ "$major" -ge 3 ] && [ "$minor" -ge 11 ]; then
            python_cmd="$cmd"
            break
        fi
    fi
done
[ -z "$python_cmd" ] && error "Python 3.11+ required. Install from https://python.org"
success "Found: $($python_cmd --version)"

# --- 2. Check Ollama ---
info "Checking Ollama..."
if ! command -v ollama &>/dev/null; then
    error "Ollama not found. Install from https://ollama.com then re-run this script."
fi
success "Ollama found: $(ollama --version 2>/dev/null || echo 'installed')"

# --- 3. Pull Qwen3.5-9B ---
info "Checking Qwen3.5-9B model..."
if ollama list 2>/dev/null | grep -q "qwen3.5:9b"; then
    success "qwen3.5:9b already pulled."
else
    info "Pulling qwen3.5:9b (~5.7 GB download — this takes a while)..."
    ollama pull qwen3.5:9b
    success "qwen3.5:9b pulled."
fi

# --- 4. Virtual environment ---
info "Setting up Python virtual environment..."
if [ ! -d ".venv" ]; then
    $python_cmd -m venv .venv
    success "Created .venv"
else
    success ".venv already exists."
fi

source .venv/bin/activate || { error "Failed to activate venv."; }

# --- 5. Core dependencies ---
info "Installing core Python dependencies..."
pip install --upgrade pip -q
pip install -r requirements.txt -q
success "Core dependencies installed."

# --- 6. OKX SDK ---
info "Installing OKX SDK..."
pip install python-okx -q && success "python-okx installed." || warn "python-okx failed — check manually."
echo ""
echo "Optional: for semantic vector memory (better learning from past trades):"
echo "  pip install qdrant-client[fastembed]"
echo ""

# --- 7. Config file ---
info "Setting up config..."
if [ ! -f "config.yaml" ]; then
    cp config.example.yaml config.yaml
    success "config.yaml created from template."
else
    success "config.yaml already exists."
fi

if [ ! -f ".env" ]; then
    cp .env.example .env
    success ".env created from template."
fi

# --- 8. Create directories ---
mkdir -p logs memory
success "logs/ and memory/ directories ready."

# --- 9. OpenClaw (optional — for Telegram interface) ---
info "Checking OpenClaw..."
if command -v openclaw &>/dev/null; then
    success "OpenClaw already installed: $(openclaw --version 2>/dev/null || echo 'found')"
else
    warn "OpenClaw not found. To enable Telegram monitoring, install it:"
    echo "  Option A (npm):  npm install -g openclaw"
    echo "  Option B:        see https://openclaw.ai"
    echo "  Then fill in openclaw.yaml and run: openclaw --config openclaw.yaml"
fi

# --- 10. Test Ollama connection ---
info "Testing Ollama connection..."
if curl -sf http://localhost:11434/api/tags > /dev/null 2>&1; then
    success "Ollama is running and reachable."
else
    warn "Ollama is not running. Start it with: ollama serve"
fi

echo ""
echo "=================================================="
echo -e "${GREEN}Setup complete!${NC}"
echo "=================================================="
echo ""
echo "Next steps:"
echo "  1. Edit config.yaml — add your OKX API credentials"
echo "  2. Get OKX API keys:"
echo "     Demo trading: https://www.okx.com/demo-trading"
echo "     (Create demo account → API → Create API Key)"
echo "  3. Make sure Ollama is running: ollama serve"
echo "  4. Test a single instrument:  python main.py --ticker BTC-USDT-SWAP"
echo "  5. Run the full daemon:        python main.py"
echo ""
echo "OKX API key setup:"
echo "  - Go to demo.okx.com (paper trading — no real money)"
echo "  - Account → API → Create API Key"
echo "  - Enable: Read + Trade permissions"
echo "  - Copy API Key, Secret Key, and Passphrase into config.yaml"
echo "  - Keep OKX_FLAG=1 for demo mode"
echo ""
