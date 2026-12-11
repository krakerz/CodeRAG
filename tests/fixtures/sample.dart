import 'dart:math';

const int limit = 10;

class Animal {
  final String name;

  Animal(this.name);

  String speak() {
    return '$name makes a sound';
  }
}

enum Kind { cat, dog }

mixin Swimmer {
  void swim() {}
}

String topLevel(int x) {
  return 'v$x';
}

int add(int a, int b) => a + b;
