# First interactive login of an account without a password (the image ships `debian` locked, SSH key
# only): ask for one. Ctrl-C skips; it asks again at the next login. Scripts (ssh host 'cmd', scp,
# rsync) do not run login shells, so they are not stopped by this.
case $- in *i*) ;; *) return 0 2>/dev/null || exit 0 ;; esac
if [ "$(id -u)" != 0 ] && command -v sudo >/dev/null; then
	case $(sudo -n getent shadow "$(id -un)" 2>/dev/null | cut -d: -f2) in
	'*' | '!'* | '')	# locked or empty; a failed sudo (no rights) prints nothing: say nothing
		if sudo -n true 2>/dev/null; then
			echo "Account $(id -un) has no password yet. Set one now (used for SSH and the console;"
			echo "sudo stays passwordless). Ctrl-C to skip until the next login."
			sudo passwd "$(id -un)" || echo "No password set."
		fi ;;
	esac
fi
