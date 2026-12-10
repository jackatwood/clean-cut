#!/bin/bash
# Double-click this file to build Clean Cut.app.
cd "$(dirname "$0")"
bash build_clean_cut_app.sh
printf '\nPress Return to close this window...'
read -r _
