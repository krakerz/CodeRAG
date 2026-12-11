using System;

namespace Demo
{
    public interface IGreeter
    {
        string Greet(string name);
    }

    public enum Level { Low, High }

    public struct Point
    {
        public int X;
        public int Y;
    }

    public class Greeter : IGreeter
    {
        private readonly string _prefix;

        public Greeter(string prefix)
        {
            _prefix = prefix;
        }

        public string Greet(string name)
        {
            return _prefix + name;
        }

        public int Count { get; set; }
    }
}
