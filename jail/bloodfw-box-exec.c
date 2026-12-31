#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <linux/landlock.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

#ifndef LANDLOCK_ACCESS_FS_RESOLVE_UNIX
#define LANDLOCK_ACCESS_FS_RESOLVE_UNIX (1ULL << 16)
#endif
#ifndef LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET
#define LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET (1ULL << 0)
#endif
#ifndef LANDLOCK_SCOPE_SIGNAL
#define LANDLOCK_SCOPE_SIGNAL (1ULL << 1)
#endif

#define MAX_PASS_PORTS 64

static int ll_create_ruleset(const struct landlock_ruleset_attr *attr, size_t size, uint32_t flags) {
    return (int)syscall(SYS_landlock_create_ruleset, attr, size, flags);
}

static int ll_restrict_self(int ruleset_fd, uint32_t flags) {
    return (int)syscall(SYS_landlock_restrict_self, ruleset_fd, flags);
}

static int parse_port(const char *s, uint16_t *out) {
    if (!s || !*s) return -1;
    char *end = NULL;
    errno = 0;
    unsigned long v = strtoul(s, &end, 10);
    if (errno != 0 || !end || *end != '\0' || v == 0 || v > 65535UL) return -1;
    *out = (uint16_t)v;
    return 0;
}

static int probe_tcp_loopback(uint16_t port) {
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

    int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    int ok = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    close(fd);
    return ok == 0 ? 0 : -1;
}

static int wait_for_door(pid_t door_pid, uint16_t door_port, const uint16_t *pass_ports, int n_pass, int timeout_ms) {
    for (int elapsed = 0; elapsed < timeout_ms; elapsed += 2) {
        int st = 0;
        pid_t w = waitpid(door_pid, &st, WNOHANG);
        if (w == door_pid) {
            fprintf(stderr, "bloodfw-box-exec: gate door exited before becoming ready\n");
            return -1;
        }
        if (w < 0 && errno != EINTR) {
            perror("bloodfw-box-exec: waitpid");
            return -1;
        }
        if (probe_tcp_loopback(door_port) == 0) {
            int all_ok = 1;
            for (int p = 0; p < n_pass; p++) {
                if (probe_tcp_loopback(pass_ports[p]) != 0) {
                    all_ok = 0;
                    break;
                }
            }
            if (all_ok) return 0;
        }
        usleep(2000);
    }
    fprintf(stderr, "bloodfw-box-exec: door on 127.0.0.1:%u did not become ready within %d ms\n",
            (unsigned)door_port, timeout_ms);
    return -1;
}

static int apply_landlock(int scope_only) {
    int abi = ll_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION);
    int need_abi = scope_only ? 6 : 9;
    if (abi < 0) {
        fprintf(stderr, "bloodfw-box-exec: Landlock is unavailable (%s); refusing to start\n", strerror(errno));
        return -1;
    }
    if (abi < need_abi) {
        fprintf(stderr, "bloodfw-box-exec: Landlock ABI %d is older than required %d; refusing to start\n",
                abi, need_abi);
        return -1;
    }
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        perror("bloodfw-box-exec: prctl(PR_SET_NO_NEW_PRIVS)");
        return -1;
    }

    struct landlock_ruleset_attr attr;
    memset(&attr, 0, sizeof(attr));
    if (!scope_only) {
        attr.handled_access_fs = LANDLOCK_ACCESS_FS_RESOLVE_UNIX;
    }
    attr.scoped = LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET | LANDLOCK_SCOPE_SIGNAL;

    int ruleset_fd = ll_create_ruleset(&attr, sizeof(attr), 0);
    if (ruleset_fd < 0) {
        fprintf(stderr, "bloodfw-box-exec: landlock_create_ruleset failed (%s); refusing to start\n", strerror(errno));
        return -1;
    }
    if (ll_restrict_self(ruleset_fd, 0) != 0) {
        fprintf(stderr, "bloodfw-box-exec: landlock_restrict_self failed (%s); refusing to start\n", strerror(errno));
        close(ruleset_fd);
        return -1;
    }
    if (close(ruleset_fd) != 0) {
        perror("bloodfw-box-exec: close(ruleset_fd)");
        return -1;
    }
    return 0;
}

/* Ctrl+C and Ctrl+\\ go to every process in the terminal's foreground group. The box and its door must outlive
 * them, so they ignore both; the agent gets the normal behaviour back and decides for itself. */
static void terminal_keys(void (*what)(int)) {
    signal(SIGINT, what);
    signal(SIGQUIT, what);
}

int main(int argc, char **argv) {
    /* Outside the box: bloodfw-box-exec --hold-keys PROGRAM ARGS... */
    if (argc >= 3 && strcmp(argv[1], "--hold-keys") == 0) {
        terminal_keys(SIG_IGN);
        execv(argv[2], &argv[2]);
        fprintf(stderr, "bloodfw-box-exec: execv(%s): %s\n", argv[2], strerror(errno));
        return 1;
    }

    const char *gate_bin = NULL;
    const char *gate_sock = NULL;
    uint16_t door_port = 18080;
    uint16_t pass_ports[MAX_PASS_PORTS];
    int n_pass = 0;
    int scope_only = 0;

    int i = 1;
    while (i < argc) {
        if (strcmp(argv[i], "--") == 0) {
            i++;
            break;
        } else if (strcmp(argv[i], "--gate-bin") == 0 && i + 1 < argc) {
            gate_bin = argv[++i];
        } else if (strcmp(argv[i], "--gate-sock") == 0 && i + 1 < argc) {
            gate_sock = argv[++i];
        } else if (strcmp(argv[i], "--door-port") == 0 && i + 1 < argc) {
            if (parse_port(argv[++i], &door_port) != 0) {
                fprintf(stderr, "bloodfw-box-exec: invalid --door-port\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--pass") == 0 && i + 1 < argc) {
            if (n_pass >= MAX_PASS_PORTS) {
                fprintf(stderr, "bloodfw-box-exec: too many --pass ports\n");
                return 2;
            }
            if (parse_port(argv[++i], &pass_ports[n_pass]) != 0) {
                fprintf(stderr, "bloodfw-box-exec: invalid --pass port\n");
                return 2;
            }
            n_pass++;
        } else if (strcmp(argv[i], "--scope-only") == 0) {
            scope_only = 1;
        } else {
            fprintf(stderr, "bloodfw-box-exec: unknown option %s\n", argv[i]);
            return 2;
        }
        i++;
    }
    if (i >= argc) {
        fprintf(stderr, "bloodfw-box-exec: missing command\n");
        return 2;
    }

    pid_t door_pid = -1;
    if (gate_bin || gate_sock) {
        if (!gate_bin || !gate_sock) {
            fprintf(stderr, "bloodfw-box-exec: --gate-bin and --gate-sock must be given together\n");
            return 2;
        }
        door_pid = fork();
        if (door_pid < 0) {
            perror("bloodfw-box-exec: fork");
            return 1;
        }
        if (door_pid == 0) {
            char port_s[16];
            snprintf(port_s, sizeof(port_s), "%u", (unsigned)door_port);
            char *dargv[4 + MAX_PASS_PORTS * 2 + 1];
            char pass_strs[MAX_PASS_PORTS][16];
            int k = 0;
            dargv[k++] = (char *)gate_bin;
            dargv[k++] = "--door";
            dargv[k++] = port_s;
            dargv[k++] = (char *)gate_sock;
            for (int p = 0; p < n_pass; p++) {
                snprintf(pass_strs[p], sizeof(pass_strs[p]), "%u", (unsigned)pass_ports[p]);
                dargv[k++] = "--pass";
                dargv[k++] = pass_strs[p];
            }
            dargv[k] = NULL;
            execv(gate_bin, dargv);
            perror("bloodfw-box-exec: execv(gate_bin)");
            _exit(127);
        }
        if (wait_for_door(door_pid, door_port, pass_ports, n_pass, 5000) != 0) {
            kill(door_pid, SIGKILL);
            waitpid(door_pid, NULL, 0);
            return 1;
        }
    }

    if (apply_landlock(scope_only) != 0) {
        if (door_pid > 0) {
            kill(door_pid, SIGKILL);
            waitpid(door_pid, NULL, 0);
        }
        return 1;
    }

    terminal_keys(SIG_DFL);
    execvp(argv[i], &argv[i]);
    fprintf(stderr, "bloodfw-box-exec: execvp(%s): %s\n", argv[i], strerror(errno));
    // The signal scope can deny kill after Landlock is active. Never
    // wait for a running door in that case. Exiting tears down the PID namespace.
    if (door_pid > 0 && kill(door_pid, SIGKILL) == 0) {
        waitpid(door_pid, NULL, 0);
    }
    return 127;
}
