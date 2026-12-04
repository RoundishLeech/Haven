#!/bin/sh
set -eu

install -d -m 0755 /var/lib/haven
printf '%s\n' 'Haven first-boot probe completed. Guest provisioning has not been performed.' \
    > /var/lib/haven/first-boot-probe
echo 'Haven first-boot probe completed.'
