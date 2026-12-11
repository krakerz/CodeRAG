#!/bin/bash
set -e

NAME=world

greet() {
  echo "hello $1"
}

function cleanup {
  rm -f /tmp/x
}

greet "$NAME"
cleanup
