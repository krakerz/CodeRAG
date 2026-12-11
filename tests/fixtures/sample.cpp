#include <string>

namespace demo {

class Widget {
public:
    Widget(int n) : n_(n) {}
    int size() const { return n_; }

private:
    int n_;
};

struct Pair {
    int a;
    int b;
};

int helper(int x) {
    return x + 1;
}

}  // namespace demo

int Widget_free(int y) { return y; }
