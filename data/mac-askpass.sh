#!/bin/sh
# Nested sudo from Homebrew. The Mac lock window is the only prompt.
# This program does not read, store, or type a password.
exec /usr/bin/osascript -e 'do shell script "true" with administrator privileges' >/dev/null
