package main

import "fmt"

const Limit = 3

type Point struct {
	X, Y int
}

type Namer interface {
	Name() string
}

type ID int

func (p Point) Sum() int {
	return p.X + p.Y
}

func NewPoint(x, y int) *Point {
	return &Point{x, y}
}

func main() {
	fmt.Println(NewPoint(1, 2).Sum())
}
