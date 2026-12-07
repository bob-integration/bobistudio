// Minimal JSON reader/writer for the bobi-rdmad control protocol (one object per line).
// Parsing keeps, for every value, its canonical re-serialization so that objects such as
// flow_def / fabrics_options can be handed to MXL as text without a full JSON library.
#pragma once

#include <cstdint>
#include <cstdio>
#include <map>
#include <memory>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace json
{
    struct Value
    {
        enum class Type { Null, Bool, Number, String, Array, Object };
        Type type = Type::Null;
        bool b = false;
        double num = 0.0;
        std::string str;                                // String value, or the number's source text
        std::vector<Value> arr;
        std::vector<std::pair<std::string, Value>> obj; // insertion order kept

        bool isNull() const { return type == Type::Null; }
        bool isObject() const { return type == Type::Object; }
        bool isString() const { return type == Type::String; }
        bool isNumber() const { return type == Type::Number; }

        Value const* get(std::string const& key) const
        {
            if (type != Type::Object) return nullptr;
            for (auto const& kv : obj)
                if (kv.first == key) return &kv.second;
            return nullptr;
        }
    };

    inline std::string quote(std::string const& s)
    {
        std::string out;
        out.reserve(s.size() + 2);
        out.push_back('"');
        for (unsigned char c : s)
        {
            switch (c)
            {
                case '"':  out += "\\\""; break;
                case '\\': out += "\\\\"; break;
                case '\n': out += "\\n"; break;
                case '\r': out += "\\r"; break;
                case '\t': out += "\\t"; break;
                case '\b': out += "\\b"; break;
                case '\f': out += "\\f"; break;
                default:
                    if (c < 0x20)
                    {
                        char buf[8];
                        std::snprintf(buf, sizeof buf, "\\u%04x", c);
                        out += buf;
                    }
                    else
                        out.push_back(static_cast<char>(c));
            }
        }
        out.push_back('"');
        return out;
    }

    inline std::string dump(Value const& v)
    {
        switch (v.type)
        {
            case Value::Type::Null:   return "null";
            case Value::Type::Bool:   return v.b ? "true" : "false";
            case Value::Type::Number: return v.str;
            case Value::Type::String: return quote(v.str);
            case Value::Type::Array:
            {
                std::string s = "[";
                for (std::size_t i = 0; i < v.arr.size(); ++i)
                {
                    if (i) s += ",";
                    s += dump(v.arr[i]);
                }
                return s + "]";
            }
            case Value::Type::Object:
            {
                std::string s = "{";
                for (std::size_t i = 0; i < v.obj.size(); ++i)
                {
                    if (i) s += ",";
                    s += quote(v.obj[i].first) + ":" + dump(v.obj[i].second);
                }
                return s + "}";
            }
        }
        return "null";
    }

    class Parser
    {
    public:
        explicit Parser(std::string const& text) : _s(text) {}

        Value parse()
        {
            auto v = value(0);
            ws();
            if (_p != _s.size()) fail("trailing characters");
            return v;
        }

    private:
        [[noreturn]] void fail(char const* what) { throw std::invalid_argument(std::string("JSON: ") + what + " at offset " + std::to_string(_p)); }

        void ws()
        {
            while (_p < _s.size() && (_s[_p] == ' ' || _s[_p] == '\t' || _s[_p] == '\n' || _s[_p] == '\r')) ++_p;
        }

        bool lit(char const* w)
        {
            std::size_t n = std::char_traits<char>::length(w);
            if (_s.compare(_p, n, w) == 0)
            {
                _p += n;
                return true;
            }
            return false;
        }

        Value value(int depth)
        {
            if (depth > 64) fail("nesting too deep");
            ws();
            if (_p >= _s.size()) fail("unexpected end");
            Value v;
            char c = _s[_p];
            if (c == '{')
            {
                v.type = Value::Type::Object;
                ++_p;
                ws();
                if (_p < _s.size() && _s[_p] == '}') { ++_p; return v; }
                for (;;)
                {
                    ws();
                    if (_p >= _s.size() || _s[_p] != '"') fail("expected key");
                    auto k = string();
                    ws();
                    if (_p >= _s.size() || _s[_p] != ':') fail("expected ':'");
                    ++_p;
                    v.obj.emplace_back(std::move(k), value(depth + 1));
                    ws();
                    if (_p < _s.size() && _s[_p] == ',') { ++_p; continue; }
                    if (_p < _s.size() && _s[_p] == '}') { ++_p; return v; }
                    fail("expected ',' or '}'");
                }
            }
            if (c == '[')
            {
                v.type = Value::Type::Array;
                ++_p;
                ws();
                if (_p < _s.size() && _s[_p] == ']') { ++_p; return v; }
                for (;;)
                {
                    v.arr.push_back(value(depth + 1));
                    ws();
                    if (_p < _s.size() && _s[_p] == ',') { ++_p; continue; }
                    if (_p < _s.size() && _s[_p] == ']') { ++_p; return v; }
                    fail("expected ',' or ']'");
                }
            }
            if (c == '"')
            {
                v.type = Value::Type::String;
                v.str = string();
                return v;
            }
            if (lit("true")) { v.type = Value::Type::Bool; v.b = true; return v; }
            if (lit("false")) { v.type = Value::Type::Bool; v.b = false; return v; }
            if (lit("null")) return v;
            if (c == '-' || (c >= '0' && c <= '9'))
            {
                std::size_t start = _p;
                if (_s[_p] == '-') ++_p;
                while (_p < _s.size() && ((_s[_p] >= '0' && _s[_p] <= '9') || _s[_p] == '.' || _s[_p] == 'e' || _s[_p] == 'E' || _s[_p] == '+' || _s[_p] == '-'))
                    ++_p;
                v.type = Value::Type::Number;
                v.str = _s.substr(start, _p - start);
                try { v.num = std::stod(v.str); }
                catch (...) { fail("bad number"); }
                return v;
            }
            fail("unexpected character");
        }

        static void utf8(std::string& out, unsigned cp)
        {
            if (cp < 0x80) out.push_back(static_cast<char>(cp));
            else if (cp < 0x800) { out.push_back(static_cast<char>(0xC0 | (cp >> 6))); out.push_back(static_cast<char>(0x80 | (cp & 0x3F))); }
            else if (cp < 0x10000) { out.push_back(static_cast<char>(0xE0 | (cp >> 12))); out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F))); out.push_back(static_cast<char>(0x80 | (cp & 0x3F))); }
            else { out.push_back(static_cast<char>(0xF0 | (cp >> 18))); out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F))); out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F))); out.push_back(static_cast<char>(0x80 | (cp & 0x3F))); }
        }

        unsigned hex4()
        {
            if (_p + 4 > _s.size()) fail("bad \\u escape");
            unsigned cp = std::stoul(_s.substr(_p, 4), nullptr, 16);
            _p += 4;
            return cp;
        }

        std::string string()
        {
            ++_p; // opening quote
            std::string out;
            while (_p < _s.size())
            {
                char c = _s[_p++];
                if (c == '"') return out;
                if (c != '\\') { out.push_back(c); continue; }
                if (_p >= _s.size()) break;
                char e = _s[_p++];
                switch (e)
                {
                    case '"': out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/': out.push_back('/'); break;
                    case 'b': out.push_back('\b'); break;
                    case 'f': out.push_back('\f'); break;
                    case 'n': out.push_back('\n'); break;
                    case 'r': out.push_back('\r'); break;
                    case 't': out.push_back('\t'); break;
                    case 'u':
                    {
                        unsigned cp = hex4();
                        if (cp >= 0xD800 && cp < 0xDC00 && _s.compare(_p, 2, "\\u") == 0)
                        {
                            _p += 2;
                            unsigned lo = hex4();
                            cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                        }
                        utf8(out, cp);
                        break;
                    }
                    default: fail("bad escape");
                }
            }
            fail("unterminated string");
        }

        std::string const& _s;
        std::size_t _p = 0;
    };

    inline Value parse(std::string const& text) { return Parser(text).parse(); }

    // Small builder for replies: Obj().add("ok", true).add("x", 3).str()
    class Obj
    {
    public:
        Obj& raw(std::string const& k, std::string const& rawJson) { sep(); _s += quote(k) + ":" + rawJson; return *this; }
        Obj& add(std::string const& k, std::string const& v) { return raw(k, quote(v)); }
        Obj& add(std::string const& k, char const* v) { return raw(k, quote(v)); }
        Obj& add(std::string const& k, bool v) { return raw(k, v ? "true" : "false"); }
        Obj& add(std::string const& k, int v) { return raw(k, std::to_string(v)); }
        Obj& add(std::string const& k, long v) { return raw(k, std::to_string(v)); }
        Obj& add(std::string const& k, long long v) { return raw(k, std::to_string(v)); }
        Obj& add(std::string const& k, unsigned long v) { return raw(k, std::to_string(v)); }
        Obj& add(std::string const& k, unsigned long long v) { return raw(k, std::to_string(v)); }
        Obj& add(std::string const& k, double v) { char b[64]; std::snprintf(b, sizeof b, "%.3f", v); return raw(k, b); }
        std::string str() const { return "{" + _s + "}"; }

    private:
        void sep() { if (!_s.empty()) _s += ","; }
        std::string _s;
    };
}
