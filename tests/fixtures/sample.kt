package demo

import kotlin.math.max

const val LIMIT = 5

interface Shape {
    fun area(): Double
}

data class Point(val x: Int, val y: Int)

class Square(private val side: Double) : Shape {
    override fun area(): Double = side * side

    fun scale(k: Double): Square {
        return Square(side * k)
    }
}

object Registry {
    fun size() = 0
}

fun topLevel(a: Int, b: Int): Int {
    return max(a, b)
}
