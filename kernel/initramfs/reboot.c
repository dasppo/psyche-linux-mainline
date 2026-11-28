/* The RAM rescue has no init service to handle BusyBox's usual reboot signal. */
#define _GNU_SOURCE
#include <linux/reboot.h>
#include <stdio.h>
#include <string.h>
#include <sys/syscall.h>
#include <unistd.h>

int main(int argc, char **argv)
{
    int command = LINUX_REBOOT_CMD_RESTART;
    const char *reason = NULL;

    if (argc == 2 && strcmp(argv[1], "bootloader") == 0) {
        command = LINUX_REBOOT_CMD_RESTART2;
        reason = "bootloader";
    } else if (argc != 1) {
        fputs("usage: reboot [bootloader]\n", stderr);
        return 2;
    }
    sync();
    syscall(SYS_reboot, LINUX_REBOOT_MAGIC1, LINUX_REBOOT_MAGIC2, command, reason);
    perror("reboot");
    return 1;
}
