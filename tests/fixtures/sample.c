#include <stdio.h>

#define MAX 10

struct point {
    int x;
    int y;
};

enum color { RED, GREEN };

typedef int myint;

static int add(int a, int b)
{
    return a + b;
}

int main(void)
{
    printf("%d\n", add(1, 2));
    return 0;
}
