#!/bin/bash

# PathUp Redis Cache Clearer for Linux/Ubuntu VPS
# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

echo -e "${BLUE}========================================================${NC}"
echo -e "${BLUE}   PathUp Redis Cache Clearer (Linux VPS version)${NC}"
echo -e "${BLUE}========================================================${NC}"
echo ""

# Check if redis-cli is installed
if ! command -v redis-cli &> /dev/null; then
    echo -e "${RED}Error: 'redis-cli' is not installed or not found in PATH.${NC}"
    echo -e "Please install redis first: sudo apt install redis-server"
    exit 1
fi

echo -e "Select cache clearing mode:"
echo -e "1) ${GREEN}Safe Clear${NC} (Only clears Django website Cache - DB 1)"
echo -e "   ${YELLOW}Recommended:${NC} Keeps Celery queues and background jobs intact."
echo -e "2) ${RED}Full Clear${NC} (Clears ALL Redis databases - DB 0, 1, and 2)"
echo -e "   ${YELLOW}Warning:${NC} Wipes Celery task queues and background processes."
echo -e "3) Exit"
echo ""

read -p "Enter choice [1-3]: " choice

case $choice in
    1)
        echo -e "\nRunning 'redis-cli -n 1 flushdb'..."
        if redis-cli -n 1 flushdb; then
            echo -e "\n${GREEN}Success: Django Cache (DB 1) cleared successfully.${NC}"
        else
            echo -e "\n${RED}Error: Failed to connect to Redis server.${NC}"
        fi
        ;;
    2)
        echo -e "\n${RED}WARNING: This will wipe all Celery tasks and background queues.${NC}"
        read -p "Are you sure you want to proceed? [y/N]: " confirm
        if [[ $confirm =~ ^[Yy]$ ]]; then
            echo -e "\nRunning 'redis-cli flushall'..."
            if redis-cli flushall; then
                echo -e "\n${GREEN}Success: Entire Redis cache cleared successfully.${NC}"
            else
                echo -e "\n${RED}Error: Failed to connect to Redis server.${NC}"
            fi
        else
            echo -e "\nOperation cancelled."
        fi
        ;;
    3)
        echo -e "\nExiting."
        exit 0
        ;;
    *)
        echo -e "\n${RED}Invalid choice. Exiting.${NC}"
        exit 1
        ;;
esac
