using System;

namespace Demo.Parts;

/// <summary>Turns.</summary>
public class Sprocket
{
    public int Teeth { get; set; }

    public int Turn() => Teeth;
}

public record Gear(int Size);
