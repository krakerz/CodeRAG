import { readFileSync } from "fs";

export const VERSION = "1.0";

export interface Shape {
  area(): number;
}

export type Id = string | number;

export enum Color {
  Red,
  Green,
}

export class Circle implements Shape {
  constructor(private r: number) {}

  area(): number {
    return Math.PI * this.r ** 2;
  }

  perimeter(): number {
    return 2 * Math.PI * this.r;
  }
}

export function load(path: string): string {
  return readFileSync(path, "utf8");
}

export const double = (x: number): number => x * 2;

function local() {
  return 1;
}
