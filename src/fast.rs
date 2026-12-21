//! Traductor rápido para las regex que genera pathspec.
//!
//! pathspec solo produce un subconjunto muy pequeño de la sintaxis de regex.
//! Este módulo reconoce EXACTAMENTE ese subconjunto y devuelve `None` ante
//! cualquier otra cosa; entonces se usa el traductor general de Python
//! (`_translate.py`), que analiza la regex con el parser del propio `re`.
//!
//! Que devuelva `Some` garantiza además que Python compilaría la regex sin
//! errores ni avisos, y por eso `_patterns.py` puede retrasar `re.compile`.
//!
//! `[^/]*`, `[^/]+` y `.+` se emiten como clases de bytes (`(?-u:...)`): sobre
//! UTF-8 válido el resultado es el mismo, porque lo que venga detrás (un
//! literal, una clase Unicode o el final) nunca puede empezar en mitad de un
//! carácter, y el autómata es mucho más pequeño. La excepción, otra repetición
//! de bytes justo detrás de un `+`, se rechaza.

const DIR_MARK: &str = "(?P<ps_d>/)";
/// Final de texto según Python: también justo antes de un `\n` final.
const END: &str = "(?:\\n?\\z)";

/// (texto que genera pathspec, equivalente en Rust). Orden: los más largos primero.
const TOKENS: &[(&str, &str)] = &[
    ("(?:(?P<ps_d>/)|$)", "(?:(?P<ps_d>/)|(?:\\n?\\z))"),
    (DIR_MARK, DIR_MARK),
    ("(?:.+/)?", "(?:(?-u:[^\\n])+/)?"),
    ("(?:/.+)?", "(?:/(?-u:[^\\n])+)?"),
    ("(?:/|$)", "(?:/|(?:\\n?\\z))"),
    ("[^/]*", "(?-u:[^/])*"),
    ("[^/]+", "(?-u:[^/])+"),
    ("[^/]", "[^/]"),
];

fn push_literal(out: &mut String, c: char) {
    if c.is_ascii_alphanumeric() || matches!(c, '_' | '/') || !c.is_ascii() {
        out.push(c);
    } else {
        out.push_str(&format!("\\x{:02X}", c as u32));
    }
}

/// Clase sencilla: literales y rangos alfanuméricos ascendentes. Devuelve lo que
/// queda tras `]`. Todo lo ambiguo (`[[`, `--`, `\`, `]` inicial...) da `None`.
fn class<'a>(rest: &'a str, out: &mut String) -> Option<&'a str> {
    let mut body = rest.strip_prefix('[')?;
    out.push('[');
    if let Some(b) = body.strip_prefix('^') {
        out.push('^');
        body = b;
    }
    let close = body.find(']')?;
    let chars: Vec<char> = body[..close].chars().collect();
    if chars.is_empty() {
        return None;
    }
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        if matches!(c, '[' | '\\' | '&' | '~' | '|' | '-' | '^') {
            return None;
        }
        if chars.get(i + 1) == Some(&'-') {
            let hi = *chars.get(i + 2)?;
            if !c.is_ascii_alphanumeric() || !hi.is_ascii_alphanumeric() || c > hi {
                return None;
            }
            out.push(c);
            out.push('-');
            out.push(hi);
            i += 3;
        } else {
            push_literal(out, c);
            i += 1;
        }
    }
    out.push(']');
    Some(&body[close + 1..])
}

pub fn translate(src: &str) -> Option<String> {
    // Patrones especiales que pathspec genera sin ancla inicial.
    match src {
        "." => return Some("[^\\n]".to_owned()),
        "/" | DIR_MARK => return Some(src.to_owned()),
        _ => {}
    }
    let mut rest = src.strip_prefix('^')?;
    let mut out = String::with_capacity(src.len() * 2);
    out.push_str("\\A");
    'outer: while let Some(c) = rest.chars().next() {
        if matches!(c, '(' | '[') {
            for (from, to) in TOKENS {
                if let Some(r) = rest.strip_prefix(from) {
                    // Un cuantificador detrás cambiaría el significado del token.
                    if r.starts_with(['*', '+', '?', '{']) {
                        return None;
                    }
                    // `$` no consume el `\n` final en Python, pero END sí: solo es
                    // equivalente si no queda nada detrás.
                    if to.ends_with("\\z))") && !r.is_empty() {
                        return None;
                    }
                    // Tras un `+` de bytes, otra repetición de bytes podría repartirse
                    // un mismo carácter ("日" haría coincidir `[^/]+[^/]+`).
                    if matches!(*from, "[^/]+" | "(?:/.+)?")
                        && (r.starts_with("[^/]") || r.starts_with("(?:.+/)?"))
                    {
                        return None;
                    }
                    // Python no admite dos grupos con el mismo nombre.
                    if to.contains(DIR_MARK) && out.contains(DIR_MARK) {
                        return None;
                    }
                    out.push_str(to);
                    rest = r;
                    continue 'outer;
                }
            }
            if c == '(' {
                return None;
            }
            rest = class(rest, &mut out)?;
        } else if c == '\\' {
            // `re.escape()` solo escapa puntuación y espacios ASCII.
            let lit = rest[1..].chars().next()?;
            if !lit.is_ascii() || lit.is_ascii_alphanumeric() {
                return None;
            }
            push_literal(&mut out, lit);
            rest = &rest[2..];
        } else if rest == "/?$" {
            out.push_str("/?");
            out.push_str(END);
            return Some(out);
        } else if matches!(
            c,
            '.' | '^' | '$' | '*' | '+' | '?' | '{' | '}' | ')' | '|' | ']'
        ) {
            return None;
        } else {
            push_literal(&mut out, c);
            rest = &rest[c.len_utf8()..];
        }
        if rest != "/?$" && rest.starts_with(['*', '+', '?', '{']) {
            return None;
        }
    }
    Some(out)
}
