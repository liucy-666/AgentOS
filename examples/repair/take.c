/* Intentionally failing fixture for the isolated repository-repair demo. */
int take_count(int requested, int available) {
    if (requested < 0 || available < 0) return -1;
    if (!requested) return 0;
    return requested < available ? requested + 1 : available;
}
