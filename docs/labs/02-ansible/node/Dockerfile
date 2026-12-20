# A stand-in for a small Linux server: SSH, Python and a user that may use sudo.
FROM ubuntu:24.04

# The package lists stay in the image. If they were deleted, the new folder date would make
# Ansible's cache_valid_time skip the update, and no package would be found.
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-server python3 python3-apt sudo \
    && mkdir -p /run/sshd \
    && useradd --create-home --shell /bin/bash --password '*' ansible \
    && echo 'ansible ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/ansible

COPY start.sh /start.sh
CMD ["bash", "/start.sh"]
