#!/bin/bash

# --- DepthSight "One-Click" Universal Deployer ---
# Supports: Vultr, Contabo, DigitalOcean, and local Linux servers.
# Environment: Ubuntu 22.04+ recommended.

set -e

# Colors for UI
RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

echo -e "${BLUE}------------------------------------------------"
echo "    ____             __  __   _____ _       __    __ "
echo "   / __ \___  ____  / /_/ /_ / ___/(_)___ _/ /_  / /_"
echo "  / / / / _ \/ __ \/ __/ __ \\\\__ \/ / __ \`/ __ \/ __/"
echo " / /_/ /  __/ /_/ / /_/ / / /__/ / / /_/ / / / / /_  "
echo "/_____/\___/ .___/\__/_/ /_/____/_/\__, /_/ /_/\__/  "
echo "          /_/                     /____/             "
echo -e "------------------------------------------------${NC}"

# 0. CLI arguments.
# NOTE: `VAR=... sudo bash` does NOT deliver env vars — sudo strips them by
# default (env_reset). CLI flags always survive sudo, so the node referrer
# code is accepted both ways (env still works with `sudo -E` or root shell):
#   curl ... | sudo bash -s -- --referrer DSN-REF-XXXX-XXXX
CLI_REFERRER_CODE=""
while [ $# -gt 0 ]; do
    case "$1" in
        --referrer|--referral|--node-referrer)
            shift
            if [ $# -gt 0 ]; then
                CLI_REFERRER_CODE="$1"
                shift
            fi
            ;;
        --referrer=*|--referral=*|--node-referrer=*)
            CLI_REFERRER_CODE="${1#*=}"
            shift
            ;;
        --aws-cloud)
            DEPTHSIGHT_DEPLOYMENT=aws-cloud
            shift
            ;;
        *)
            shift
            ;;
    esac
done
if [ -z "${NODE_REFERRER_CODE:-}" ] && [ -n "$CLI_REFERRER_CODE" ]; then
    NODE_REFERRER_CODE="$CLI_REFERRER_CODE"
fi
# Normalize once (CRLF/whitespace) no matter the source (env, flag, prompt).
NODE_REFERRER_CODE="$(echo "${NODE_REFERRER_CODE:-}" | tr -d '\r' | xargs)"
if [ -n "$NODE_REFERRER_CODE" ]; then
    echo -e "${GREEN}[+] Using node referrer code: $NODE_REFERRER_CODE (prompt skipped)${NC}"
fi
# --- end CLI arguments ---

# UI Helpers
spinner() {
    local pid=$1
    local delay=0.1
    local spinstr='|/-\'
    while [ "$(ps a | awk '{print $1}' | grep $pid)" ]; do
        local temp=${spinstr#?}
        printf " [%c]  " "$spinstr"
        local spinstr=$temp${spinstr%"$temp"}
        sleep $delay
        printf "\b\b\b\b\b\b"
    done
    printf "    \b\b\b\b"
}

# Appends a KEY=VALUE line to .env, guaranteeing the file ends with a newline
# first. A bare `echo "..." >> .env` glues onto the previous line when it
# lacks a trailing newline — this once merged CORS_ORIGINS into
# VITE_HUB_API_URL and broke every Federation Hub call with 404s.
append_env() {
    if [ -f .env ] && [ -s .env ] && [ -n "$(tail -c 1 .env)" ]; then
        printf '\n' >> .env
    fi
    echo "$1" >> .env
}

run_with_progress() {
    local message=$1
    shift
    echo -n -e "${BLUE}[*] $message...${NC}"
    "$@" > /dev/null 2>&1 &
    spinner $!
    echo -e "${GREEN} DONE!${NC}"
}

# 1. Root Check
if [ "$EUID" -ne 0 ]; then
  echo -e "${RED}[!] Please run as root (use sudo).${NC}"
  exit 1
fi

# AWS Cloud uses a prepared checkout and its persisted .env. The public
# installer retains its bootstrap and one-command behavior.
if [ -f ./infra/compose_mode.sh ]; then
    source ./infra/compose_mode.sh
    case "$(deployment_mode)" in
        aws-cloud) deploy_aws_hub; exit ;;
        self-hosted) ;;
        *) echo 'Invalid DEPTHSIGHT_DEPLOYMENT.' >&2; exit 1 ;;
    esac
elif [ -n "${DEPTHSIGHT_DEPLOYMENT:-}" ] && [ "$DEPTHSIGHT_DEPLOYMENT" != self-hosted ]; then
    echo 'Run the AWS installer from the prepared Hub checkout.' >&2
    exit 1
fi

# 3. Initial System Setup
export DEBIAN_FRONTEND=noninteractive
export UCF_FORCE_CONFFOLD=1
apt-get update > /dev/null 2>&1
run_with_progress "Updating system packages" apt-get upgrade -y -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold"
run_with_progress "Installing base utilities" apt-get install -y -o Dpkg::Options::="--force-confold" -o Dpkg::Options::="--force-confdef" curl wget git openssl jq ufw

# Setup Swap
if [ ! -f /swapfile ]; then
    run_with_progress "Setting up 4GB swap file" sh -c "fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile && echo '/swapfile none swap sw 0 0' >> /etc/fstab"
fi

# Firewall
run_with_progress "Configuring Firewall" sh -c "ufw allow OpenSSH && ufw allow 80/tcp && ufw allow 443/tcp && ufw --force enable"

# Docker
if ! [ -x "$(command -v docker)" ]; then
    run_with_progress "Installing Docker Engine" sh -c "curl -fsSL https://get.docker.com | sh"
fi

# 3. Project Setup
if [ -f "deploy.sh" ] && [ -d "api" ]; then
    echo -e "${BLUE}[*] Detected local project files in current directory. Skipping clone...${NC}"
    PROJECT_DIR=$(pwd)
elif [ -d "/opt/depthsight/api" ]; then
    echo -e "${BLUE}[*] Detected local project in /opt/depthsight. Skipping clone...${NC}"
    PROJECT_DIR="/opt/depthsight"
    cd "$PROJECT_DIR"
else
    PROJECT_DIR="/opt/depthsight"
    if [ ! -d "$PROJECT_DIR/.git" ]; then
        echo -e "${BLUE}[*] Cloning DepthSight repository...${NC}"
        apt-get update && apt-get install -y git
        git clone https://github.com/DepthSight-Pro/DepthSight.git "$PROJECT_DIR"
    fi
    cd "$PROJECT_DIR"
fi

# Prepare files in the actual project directory, including after a fresh clone.
echo -e "${BLUE}[*] Sanitizing file endings (CRLF -> LF)...${NC}"
find . -type f \( -name '*.sh' -o -name Caddyfile -o -name '.env*' -o -name 'Dockerfile*' \) \
    -exec sed -i 's/\r$//' {} +
if [ -d gcp_key.json ]; then
    if ! rmdir -- gcp_key.json; then
        echo -e "${RED}[!] gcp_key.json must be a file. Move the existing directory first.${NC}"
        exit 1
    fi
fi
if [ ! -f gcp_key.json ]; then
    touch gcp_key.json
fi

# 4. Environment Configuration
if [ ! -f .env ]; then
    echo -e "${BLUE}[*] Generating secure .env configuration...${NC}"
    cp .env.example .env
    
    # Generate random secrets
    JWT_SECRET=$(openssl rand -base64 32)
    CONFIRMATION_SECRET=$(openssl rand -base64 32)
    API_SECRET=$(openssl rand -base64 32)
    FERNET_KEY=$(python3 -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" 2>/dev/null || echo "replace_with_fernet_key")
    
    sed -i "s|JWT_SECRET_KEY=.*|JWT_SECRET_KEY=$JWT_SECRET|g" .env
    sed -i "s|CONFIRMATION_SECRET_KEY=.*|CONFIRMATION_SECRET_KEY=$CONFIRMATION_SECRET|g" .env
    sed -i "s|API_KEY_SECRET=.*|API_KEY_SECRET=$API_SECRET|g" .env
    sed -i "s|API_ENCRYPTION_KEY=.*|API_ENCRYPTION_KEY=$FERNET_KEY|g" .env
    
    # Generate unique Redis/Postgres passwords
    POSTGRES_PASS=$(openssl rand -hex 16)
    sed -i "s|POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$POSTGRES_PASS|g" .env
    
    REDIS_BASE_PASS=$(openssl rand -hex 12)
    sed -i "s|REDIS_PASSWORD=.*|REDIS_PASSWORD=$REDIS_BASE_PASS|g" .env
    
    for SVC in API WEBSOCKET BOT CELERY MARKET_DATA; do
        PASS=$(openssl rand -hex 12)
        sed -i "s|REDIS_${SVC}_PASSWORD=.*|REDIS_${SVC}_PASSWORD=$PASS|g" .env
    done
fi

# 5. Smart Networking (IP & Mode Detection)
IP=$(curl -s -4 --max-time 2 https://ifconfig.me || hostname -I | tr ' ' '\n' | grep -v ':' | head -n 1)
DOMAIN=""
EMAIL="admin@example.com"
START_BITCART="n"
PROTOCOL="http"

# Test for a controlling terminal, including when the script arrives on stdin.
if ( : < /dev/tty ) 2>/dev/null; then
    echo -e "${BLUE}[?] Are you deploying to a Public Cloud Server (Vultr/Contabo)? (y/N):${NC}"
    read -r IS_PUBLIC < /dev/tty
    IS_PUBLIC=$(echo "$IS_PUBLIC" | tr -d '\r' | tr '[:upper:]' '[:lower:]')
    case "$IS_PUBLIC" in
        *y*|*yes*|*у*|*д*|*да*)
            IS_PUBLIC="y"
            ;;
        *)
            IS_PUBLIC="n"
            ;;
    esac
    
    if [ "$IS_PUBLIC" == "y" ]; then
        echo -e "${BLUE}[?] Enter your domain (or leave blank for ${IP}.sslip.io):${NC}"
        read -r DOMAIN < /dev/tty
        DOMAIN=$(echo "$DOMAIN" | tr -d '\r' | xargs)
        [ -z "$DOMAIN" ] && DOMAIN="${IP}.sslip.io"
        PROTOCOL="https"
        SITE_ADDRESS="$DOMAIN"

        echo -e "${BLUE}[?] Enter your email for SSL alerts (Let's Encrypt):${NC}"
        read -r EMAIL < /dev/tty
        EMAIL=$(echo "$EMAIL" | tr -d '\r' | xargs)

        echo -e "${BLUE}[?] Enable Bitcart (Crypto Payments)? (y/N):${NC}"
        read -r START_BITCART < /dev/tty
        START_BITCART=$(echo "$START_BITCART" | tr -d '\r' | tr '[:upper:]' '[:lower:]')
        case "$START_BITCART" in
            *y*|*yes*|*у*|*д*|*да*)
                START_BITCART="y"
                ;;
            *)
                START_BITCART="n"
                ;;
        esac

        if [ -z "$NODE_REFERRER_CODE" ]; then
            echo -e "${GREEN}[?] Enter Node Referrer Code if you have one (Press ENTER to skip):${NC}"
            echo -e "${BLUE}    (Using a referral code grants +10% boost and Welcome Bonus eligibility!)${NC}"
            read -r INPUT_REF < /dev/tty
            INPUT_REF=$(echo "$INPUT_REF" | tr -d '\r' | xargs)
            if [ -n "$INPUT_REF" ]; then
                NODE_REFERRER_CODE="$INPUT_REF"
            fi
        fi
    else
        # Local/Private mode - Fast track
        DOMAIN=$(hostname -I | awk '{print $1}')
        PROTOCOL="http"
        SITE_ADDRESS="http://$DOMAIN"
        echo -e "${GREEN}[+] Local mode detected. System will be available at http://$DOMAIN${NC}"

        if [ -z "$NODE_REFERRER_CODE" ]; then
            echo -e "${GREEN}[?] Enter Node Referrer Code if you have one (Press ENTER to skip):${NC}"
            echo -e "${BLUE}    (Using a referral code grants +10% boost and Welcome Bonus eligibility!)${NC}"
            read -r INPUT_REF < /dev/tty
            INPUT_REF=$(echo "$INPUT_REF" | tr -d '\r' | xargs)
            if [ -n "$INPUT_REF" ]; then
                NODE_REFERRER_CODE="$INPUT_REF"
            fi
        fi
    fi
else
    # Truly non-interactive mode (e.g. cloud-init)
    DOMAIN="${IP}.sslip.io"
    PROTOCOL="https"
    SITE_ADDRESS="$DOMAIN"
fi

# Update .env with networking
sed -i "s|PUBLIC_BASE_URL=.*|PUBLIC_BASE_URL=$PROTOCOL://$DOMAIN|g" .env
sed -i "s|VITE_API_URL=.*|VITE_API_URL=$PROTOCOL://$DOMAIN|g" .env
if grep -q "^API_DOMAIN=" .env; then
    sed -i "s|API_DOMAIN=.*|API_DOMAIN=$DOMAIN|g" .env
else
    sed -i "s|PUBLIC_BASE_URL=.*|&\nAPI_DOMAIN=$DOMAIN|g" .env
fi
WS_PROTO="ws"
[ "$PROTOCOL" == "https" ] && WS_PROTO="wss"
sed -i "s|VITE_WS_URL=.*|VITE_WS_URL=$WS_PROTO://$DOMAIN/ws|g" .env
CORS_VAL="http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174,http://localhost:8765,http://127.0.0.1:8765,$PROTOCOL://$DOMAIN"
sed -i "/CORS_ORIGINS=/d" .env
append_env "CORS_ORIGINS=$CORS_VAL"

# Force Docker internal names and Production settings
sed -i "s|POSTGRES_HOST=.*|POSTGRES_HOST=postgres|g" .env
sed -i "s|REDIS_HOST=.*|REDIS_HOST=redis|g" .env
sed -i "s|ACTIVE_TRADING_ENVIRONMENT=.*|ACTIVE_TRADING_ENVIRONMENT=mainnet|g" .env
sed -i "s|MARKET_DATA_FANOUT_MODE=.*|MARKET_DATA_FANOUT_MODE=redis|g" .env

# Export for Caddy and other settings
sed -i "/DOMAIN=/d" .env
sed -i "/ADMIN_EMAIL=/d" .env
sed -i "/EMAIL_CONFIRMATION_ENABLED=/d" .env
sed -i "/IS_CENTRAL_HUB=/d" .env
append_env "DOMAIN=$SITE_ADDRESS"
append_env "ADMIN_EMAIL=$EMAIL"
append_env "EMAIL_CONFIRMATION_ENABLED=false"
append_env "IS_CENTRAL_HUB=false"
if [ -n "$NODE_REFERRER_CODE" ]; then
    sed -i "/NODE_REFERRER_CODE=/d" .env
    append_env "NODE_REFERRER_CODE=$NODE_REFERRER_CODE"
fi

# Sync VITE_GOOGLE_CLIENT_ID with GOOGLE_CLIENT_ID for Vite build args
GC_ID=$(grep "^GOOGLE_CLIENT_ID=" .env 2>/dev/null | cut -d'=' -f2- | tr -d '\r' | xargs)
if [ -n "$GC_ID" ]; then
    sed -i "/VITE_GOOGLE_CLIENT_ID=/d" .env
    append_env "VITE_GOOGLE_CLIENT_ID=$GC_ID"
fi

# Ensure bind-mounted dirs are writable by the non-root container user (uid 1000)
mkdir -p "$PROJECT_DIR/data" "$PROJECT_DIR/data_storage" "$PROJECT_DIR/logs"
chown -R 1000:1000 "$PROJECT_DIR/data" "$PROJECT_DIR/data_storage" "$PROJECT_DIR/logs"

# 6. Start Engine
COMPOSE_CMD="docker compose"
if [ "$START_BITCART" == "y" ] || [ "$START_BITCART" == "Y" ]; then
    echo -e "${BLUE}[*] Starting DepthSight with Bitcart...${NC}"
    $COMPOSE_CMD -f docker-compose.yml -f docker-compose.bitcart.yml up -d --build
else
    echo -e "${BLUE}[*] Starting DepthSight (Standard)...${NC}"
    $COMPOSE_CMD up -d --build
fi

# 7. Setup Auto-Updater Cron Job on Host
echo -e "${BLUE}[*] Configuring host-side cron job for auto-updates...${NC}"
CRON_JOB="* * * * * root if [ -f $PROJECT_DIR/data/.update_trigger ]; then mv $PROJECT_DIR/data/.update_trigger $PROJECT_DIR/data/.update_running && echo \"--- update run \$(date -u +%FT%TZ) ---\" >> $PROJECT_DIR/logs/update.log 2>&1 && bash $PROJECT_DIR/update.sh >> $PROJECT_DIR/logs/update.log 2>&1; fi"

# Match the exact project path: a stale entry from a previous install location
# must not block installing the cron job for the current one.
if ! grep -qF "$PROJECT_DIR/data/.update_trigger" /etc/crontab; then
    echo "$CRON_JOB" >> /etc/crontab
    # Restart cron daemon to apply changes immediately
    if systemctl is-active --quiet cron; then
        systemctl restart cron
    elif systemctl is-active --quiet crond; then
        systemctl restart crond
    else
        service cron restart >/dev/null 2>&1 || service crond restart >/dev/null 2>&1 || true
    fi
    echo -e "${GREEN}[+] Cron job successfully configured in /etc/crontab${NC}"
else
    echo -e "${GREEN}[+] Cron job already configured in /etc/crontab${NC}"
fi

echo -e "${GREEN}------------------------------------------------"
echo "[+] SUCCESS! DepthSight is rising."
echo "[+] URL: $PROTOCOL://$DOMAIN"
echo "------------------------------------------------${NC}"
echo ""
echo -e "${CYAN}DepthSight deployed successfully! If you love the platform, star us on GitHub:${NC}"
echo -e "${YELLOW}⭐ https://github.com/DepthSight-Pro/DepthSight${NC}"
echo ""
