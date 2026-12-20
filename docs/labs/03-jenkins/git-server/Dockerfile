# A tiny git server without logins. Only for this lab, and only reachable from this computer.
FROM alpine:3.23
RUN apk add --no-cache git git-daemon \
    && git init --bare --initial-branch=main /srv/notes-app.git
CMD ["git", "daemon", "--reuseaddr", "--export-all", "--enable=receive-pack", "--base-path=/srv", "/srv"]
