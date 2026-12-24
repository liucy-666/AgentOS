#include <assert.h>
int take_count(int requested, int available);
int main(void) {
    assert(take_count(2, 5) == 2);
    assert(take_count(10, 3) == 3);
    assert(take_count(0, 3) == 0);
    assert(take_count(-1, 3) == -1);
}
