#!/usr/bin/env python3
"""Desenha as folhas .SchDoc do Altium em SVG, sem Altium nem KiCad.

O KiCad so importa .SchDoc pela GUI, e o PDF do OutJob do Altium e exportado a
mao -- e fica defasado (ver copiar_esquema em build.py). Este modulo le os
registros do proprio .SchDoc e desenha cada folha, para o README e o pacote
sairem sempre com o esquema do commit.

O .SchDoc e um arquivo OLE; o stream 'FileHeader' guarda registros
[u32 tamanho|tipo][ASCII 'chave=valor|...'\\0]. O indice do registro no stream
(o cabecalho fora) e o que os filhos citam em OwnerIndex. Coordenadas em
unidades de 10 mil, eixo Y para cima; '<campo>_Frac' e a fracao em 1/100000.

Desenha: componentes (com a parte e o modo de exibicao correntes), pinos,
fios, juncoes, rotulos, net labels, portas, power ports, simbolos de folha,
diretivas e no-ERC. Nao desenha imagens (o logo nao vem embutido no arquivo).
"""

import html
import math
import os
import re
import shutil
import struct
import subprocess

import olefile

# Tamanho das folhas padrao do Altium, em unidades de 10 mil (largura, altura).
FOLHAS = {
    0: (1150, 760), 1: (1550, 1110), 2: (2230, 1570), 3: (3150, 2230),
    4: (4460, 3150), 5: (950, 750), 6: (1500, 950), 7: (2000, 1500),
    8: (3200, 2000), 9: (4200, 3200), 10: (1100, 850), 11: (1400, 850),
    12: (1700, 1100),
}
# Zonas da borda (colunas, linhas) por tamanho, como o Altium imprime.
ZONAS = {0: (6, 4), 1: (8, 4), 2: (8, 6), 3: (12, 8), 4: (16, 12)}
MARGEM = 20
ESPESSURA = {0: 0.4, 1: 1.0, 2: 3.0, 3: 5.0}


# ------------------------------------------------------------------ leitura

def registros(caminho):
    """Lista de dicts, um por registro, na ordem do stream (cabecalho fora)."""
    dados = olefile.OleFileIO(caminho).openstream("FileHeader").read()
    saida, i = [], 0
    while i + 4 <= len(dados):
        n = struct.unpack("<I", dados[i:i + 4])[0]
        tamanho, tipo = n & 0xFFFFFF, n >> 24
        corpo = dados[i + 4:i + 4 + tamanho]
        i += 4 + tamanho
        if tipo != 0:
            continue  # registro binario (pino de biblioteca): nao aparece em .SchDoc
        campos = {}
        for parte in corpo.rstrip(b"\0").decode("latin1").split("|"):
            if "=" in parte:
                chave, _, valor = parte.partition("=")
                if chave.startswith("%UTF8%"):
                    chave = chave[6:]
                    valor = valor.encode("latin1").decode("utf-8", "replace")
                campos[chave] = valor
        saida.append(campos)
    return saida[1:] if saida and "HEADER" in saida[0] else saida


def num(reg, chave, padrao=0.0):
    inteiro = reg.get(chave)
    frac = reg.get(chave + "_Frac")
    if inteiro is None and frac is None:
        return padrao
    return float(inteiro or 0) + float(frac or 0) / 100000.0


def ponto(reg, prefixo="Location"):
    return num(reg, prefixo + ".X"), num(reg, prefixo + ".Y")


def cor(valor, padrao="#000000"):
    if valor is None:
        return padrao
    c = int(valor)
    return f"#{c & 255:02x}{(c >> 8) & 255:02x}{(c >> 16) & 255:02x}"


def booleano(reg, chave):
    return reg.get(chave, "F").upper() == "T"


# ------------------------------------------------------------------ desenho

class Folha:
    def __init__(self, caminho, data=None, numero=None, total=None):
        self.caminho = caminho
        self.recs = registros(caminho)
        self.cab = next((r for r in self.recs if r.get("RECORD") == "31"), {})
        estilo = int(self.cab.get("SheetStyle", 0))
        if booleano(self.cab, "UseCustomSheet"):
            self.w, self.h = num(self.cab, "CustomX"), num(self.cab, "CustomY")
        else:
            self.w, self.h = FOLHAS.get(estilo, FOLHAS[1])
        self.zonas = ZONAS.get(estilo, (8, 4))
        self.estilo = estilo
        self.fontes = self._fontes()
        self.params_doc = {r.get("Name", "").lower(): r.get("Text", "")
                           for r in self.recs
                           if r.get("RECORD") == "41" and "OwnerIndex" not in r}
        # Strings especiais que o Altium preenche na hora de imprimir. A data e a
        # do ultimo commit da folha, para a imagem nao mudar a cada build.
        nome = caminho.rsplit("/", 1)[-1]
        self.params_doc["documentname"] = nome
        self.params_doc["documentfullpathandname"] = nome
        self.params_doc["currentdate"] = data or ""
        self.params_doc["currenttime"] = ""
        if numero is not None:
            self.params_doc["sheetnumber"] = str(numero)
        if total is not None:
            self.params_doc["sheettotal"] = str(total)
        self.out = []

    def _fontes(self):
        fontes = {}
        for i in range(1, int(self.cab.get("FontIdCount", 0)) + 1):
            nome = self.cab.get(f"FontName{i}", "Times New Roman")
            fontes[i] = {
                "tamanho": float(self.cab.get(f"Size{i}", 10)),
                "familia": ("Liberation Sans, Arial, Helvetica, sans-serif"
                            if "arial" in nome.lower() or "sans" in nome.lower()
                            else "Liberation Serif, Times New Roman, Times, serif"),
                "negrito": booleano(self.cab, f"Bold{i}"),
                "italico": booleano(self.cab, f"Italic{i}"),
                "sublinhado": booleano(self.cab, f"Underline{i}"),
            }
        return fontes

    # -- primitivas SVG (Y invertido aqui, uma vez so)
    def y(self, v):
        return self.h - v

    def linha(self, pts, traco, largura=1.0, fechado=False, preench="none", tracejado=None):
        d = " ".join(f"{x:.2f},{self.y(yv):.2f}" for x, yv in pts)
        tag = "polygon" if fechado else "polyline"
        extra = f' stroke-dasharray="{tracejado}"' if tracejado else ""
        self.out.append(f'<{tag} points="{d}" fill="{preench}" stroke="{traco}" '
                        f'stroke-width="{largura:.2f}"{extra}/>')

    def texto(self, x, yv, txt, fonte_id=1, cor_txt="#000000", orient=0, just=0, tamanho=None):
        if not txt:
            return
        f = self.fontes.get(int(fonte_id or 1), self.fontes.get(1, {
            "tamanho": 10, "familia": "serif", "negrito": False,
            "italico": False, "sublinhado": False}))
        tam = tamanho or f["tamanho"]
        # justificacao Altium: 0..8 = (baixo, meio, cima) x (esq, centro, dir)
        horiz = ("start", "middle", "end")[just % 3]
        vert = (0.0, 0.35, 0.72)[just // 3]  # deslocamento da linha de base, em em
        estilo = [f'font-family="{f["familia"]}"', f'font-size="{tam:.2f}"']
        if f["negrito"]:
            estilo.append('font-weight="bold"')
        if f["italico"]:
            estilo.append('font-style="italic"')
        if f["sublinhado"]:
            estilo.append('text-decoration="underline"')
        X, Y = x, self.y(yv)
        rot = f' transform="rotate({-90 * (orient % 4)} {X:.2f} {Y:.2f})"' if orient % 4 else ""
        self.out.append(
            f'<text x="{X:.2f}" y="{Y + vert * tam:.2f}" fill="{cor_txt}" '
            f'text-anchor="{horiz}" {" ".join(estilo)}{rot}>{self._barras(txt)}</text>')

    @staticmethod
    def _barras(txt):
        """Negacao do Altium: 'R\\E\\S\\E\\T\\' = sobrelinha nos caracteres seguidos de
        '\\'; com '\\' tambem no inicio, o nome inteiro sai negado."""
        if "\\" not in txt:
            return html.escape(txt)
        if txt.startswith("\\"):  # '\' no inicio: nega o nome inteiro
            return (f'<tspan text-decoration="overline">'
                    f'{html.escape(txt.replace(chr(92), ""))}</tspan>')
        partes, i = [], 0
        while i < len(txt):
            c = txt[i]
            if i + 1 < len(txt) and txt[i + 1] == "\\":
                partes.append(f'<tspan text-decoration="overline">{html.escape(c)}</tspan>')
                i += 2
            else:
                partes.append(html.escape(c))
                i += 1
        return "".join(partes)

    def resolver(self, txt, irmaos=None):
        """'=Nome' e string especial: valor do parametro (do componente ou do documento)."""
        if not txt.startswith("="):
            return txt
        nome = txt[1:].lower()
        if irmaos and nome in irmaos:
            return irmaos[nome]
        if nome in self.params_doc:
            v = self.params_doc[nome]
            return "" if v == "*" else v
        return ""

    # -- folha
    def borda(self):
        w, h, m = self.w, self.h, MARGEM
        self.out.append(f'<rect x="0" y="0" width="{w}" height="{h}" fill="#ffffff"/>')
        if not booleano(self.cab, "BorderOn"):
            return
        self.out.append(f'<rect x="0.5" y="0.5" width="{w - 1}" height="{h - 1}" '
                        f'fill="none" stroke="#000" stroke-width="1"/>')
        self.out.append(f'<rect x="{m}" y="{m}" width="{w - 2 * m}" height="{h - 2 * m}" '
                        f'fill="none" stroke="#000" stroke-width="1"/>')
        cols, lins = self.zonas
        fam = "Liberation Serif, Times New Roman, serif"
        for i in range(cols):
            x0 = m + (w - 2 * m) * i / cols
            cx = x0 + (w - 2 * m) / cols / 2
            if i:
                for y0, y1 in ((0, m), (h - m, h)):
                    self.out.append(f'<line x1="{x0:.1f}" y1="{y0}" x2="{x0:.1f}" y2="{y1}" stroke="#000"/>')
            for yy in (m * 0.7, h - m * 0.3):
                self.out.append(f'<text x="{cx:.1f}" y="{yy:.1f}" font-size="8" font-family="{fam}" '
                                f'text-anchor="middle">{i + 1}</text>')
        for j in range(lins):
            y0 = m + (h - 2 * m) * j / lins
            cy = y0 + (h - 2 * m) / lins / 2
            if j:
                for x0, x1 in ((0, m), (w - m, w)):
                    self.out.append(f'<line x1="{x0}" y1="{y0:.1f}" x2="{x1}" y2="{y0:.1f}" stroke="#000"/>')
            for xx in (m / 2, w - m / 2):
                self.out.append(f'<text x="{xx:.1f}" y="{cy + 3:.1f}" font-size="8" font-family="{fam}" '
                                f'text-anchor="middle">{chr(65 + j)}</text>')

    def desenhar(self):
        self.borda()
        recs = self.recs
        comps = {i: r for i, r in enumerate(recs) if r.get("RECORD") == "1"}

        # parametros de cada componente, para resolver '=Value' no Comment
        params = {}
        for r in recs:
            if r.get("RECORD") == "41" and "OwnerIndex" in r:
                params.setdefault(int(r["OwnerIndex"]), {})[r.get("Name", "").lower()] = r.get("Text", "")

        def visivel(r):
            dono = r.get("OwnerIndex")
            if dono is None or int(dono) not in comps:
                return True
            comp = comps[int(dono)]
            parte = int(r.get("OwnerPartId", -1))
            if parte not in (-1, 0) and parte != int(comp.get("CurrentPartId", 1)):
                return False
            return int(r.get("OwnerPartDisplayMode", 0)) == int(comp.get("DisplayMode", 0))

        # graficos primeiro, texto por cima, como o Altium imprime
        ordem = {"14": 0, "10": 0, "7": 0, "8": 0, "12": 1, "6": 1, "27": 2, "2": 3}
        corpo = sorted((r for r in recs if visivel(r)),
                       key=lambda r: ordem.get(r.get("RECORD"), 4))
        for r in corpo:
            metodo = getattr(self, "r" + r.get("RECORD", "x"), None)
            if metodo:
                dono = r.get("OwnerIndex")
                metodo(r, comps.get(int(dono)) if dono is not None else None,
                       params.get(int(dono), {}) if dono is not None else {})
        return self

    def svg(self):
        w, h = self.w, self.h
        return ('<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<svg xmlns="http://www.w3.org/2000/svg" width="{w * 0.254:.1f}mm" '
                f'height="{h * 0.254:.1f}mm" viewBox="0 0 {w} {h}" '
                'stroke-linecap="round" stroke-linejoin="round">\n'
                + "\n".join(self.out) + "\n</svg>\n")

    # -- um metodo por tipo de registro (rN = RECORD=N)
    def _larg(self, r):
        return ESPESSURA.get(int(r.get("LineWidth", 0)), 1.0)

    def r27(self, r, *_):  # fio
        n = int(r.get("LocationCount", 0))
        pts = [(num(r, f"X{i}"), num(r, f"Y{i}")) for i in range(1, n + 1)]
        self.linha(pts, cor(r.get("Color"), "#000080"), self._larg(r))

    def r6(self, r, *_):  # polilinha
        n = int(r.get("LocationCount", 0))
        pts = [(num(r, f"X{i}"), num(r, f"Y{i}")) for i in range(1, n + 1)]
        estilo = int(r.get("LineStyle", 0))
        self.linha(pts, cor(r.get("Color")), self._larg(r),
                   tracejado={1: "4,2", 2: "1,2"}.get(estilo))

    def r7(self, r, *_):  # poligono
        n = int(r.get("LocationCount", 0))
        pts = [(num(r, f"X{i}"), num(r, f"Y{i}")) for i in range(1, n + 1)]
        self.linha(pts, cor(r.get("Color")), self._larg(r), fechado=True,
                   preench=cor(r.get("AreaColor")) if booleano(r, "IsSolid") else "none")

    def r14(self, r, *_):  # retangulo
        (x1, y1), (x2, y2) = ponto(r), ponto(r, "Corner")
        solido = booleano(r, "IsSolid") and not booleano(r, "Transparent")
        self.out.append(
            f'<rect x="{min(x1, x2):.2f}" y="{self.y(max(y1, y2)):.2f}" width="{abs(x2 - x1):.2f}" '
            f'height="{abs(y2 - y1):.2f}" fill="{cor(r.get("AreaColor")) if solido else "none"}" '
            f'stroke="{cor(r.get("Color"))}" stroke-width="{self._larg(r):.2f}"/>')

    def r10(self, r, *_):  # retangulo arredondado
        (x1, y1), (x2, y2) = ponto(r), ponto(r, "Corner")
        rx, ry = num(r, "CornerXRadius"), num(r, "CornerYRadius")
        solido = booleano(r, "IsSolid")
        self.out.append(
            f'<rect x="{min(x1, x2):.2f}" y="{self.y(max(y1, y2)):.2f}" width="{abs(x2 - x1):.2f}" '
            f'height="{abs(y2 - y1):.2f}" rx="{rx:.2f}" ry="{ry:.2f}" '
            f'fill="{cor(r.get("AreaColor")) if solido else "none"}" '
            f'stroke="{cor(r.get("Color"))}" stroke-width="{self._larg(r):.2f}"/>')

    def r8(self, r, *_):  # elipse
        x, yv = ponto(r)
        rx, ry = num(r, "Radius"), num(r, "SecondaryRadius", num(r, "Radius"))
        solido = booleano(r, "IsSolid")
        self.out.append(
            f'<ellipse cx="{x:.2f}" cy="{self.y(yv):.2f}" rx="{rx:.2f}" ry="{ry:.2f}" '
            f'fill="{cor(r.get("AreaColor")) if solido else "none"}" '
            f'stroke="{cor(r.get("Color"))}" stroke-width="{self._larg(r):.2f}"/>')

    def r12(self, r, *_):  # arco (graus, anti-horario)
        x, yv = ponto(r)
        raio = num(r, "Radius")
        a0, a1 = num(r, "StartAngle"), num(r, "EndAngle", 360.0)
        varre = (a1 - a0) % 360 or 360
        if varre >= 359.999:
            self.out.append(f'<circle cx="{x:.2f}" cy="{self.y(yv):.2f}" r="{raio:.2f}" fill="none" '
                            f'stroke="{cor(r.get("Color"))}" stroke-width="{self._larg(r):.2f}"/>')
            return
        p0 = (x + raio * math.cos(math.radians(a0)), yv + raio * math.sin(math.radians(a0)))
        p1 = (x + raio * math.cos(math.radians(a1)), yv + raio * math.sin(math.radians(a1)))
        grande = 1 if varre > 180 else 0
        self.out.append(
            f'<path d="M{p0[0]:.2f},{self.y(p0[1]):.2f} A{raio:.2f},{raio:.2f} 0 {grande} 0 '
            f'{p1[0]:.2f},{self.y(p1[1]):.2f}" fill="none" stroke="{cor(r.get("Color"))}" '
            f'stroke-width="{self._larg(r):.2f}"/>')

    def r29(self, r, *_):  # juncao
        x, yv = ponto(r)
        self.out.append(f'<circle cx="{x:.2f}" cy="{self.y(yv):.2f}" r="2" '
                        f'fill="{cor(r.get("Color"), "#000080")}"/>')

    def r2(self, r, comp, _params):  # pino
        x, yv = ponto(r)
        conj = int(r.get("PinConglomerate", 0))
        if conj & 0x04:  # pino oculto
            return
        orient = conj & 3
        comp_len = num(r, "PinLength")
        dx, dy = ((1, 0), (0, 1), (-1, 0), (0, -1))[orient]
        ponta = (x + dx * comp_len, yv + dy * comp_len)
        self.linha([(x, yv), ponta], cor(r.get("Color"), "#000000"), 1.0)
        fonte = 1
        tam = 7.0
        # nome: dentro do corpo, do lado oposto ao pino
        if conj & 0x08 and r.get("Name"):
            nx, ny = x - dx * 5, yv - dy * 5
            if orient in (0, 2):
                self.texto(nx, ny, r["Name"], fonte, "#000000", 0, 5 if orient == 0 else 3, tam)
            else:
                self.texto(nx, ny, r["Name"], fonte, "#000000", 1, 5 if orient == 1 else 3, tam)
        # numero: sobre o pino, encostado no corpo
        if conj & 0x10 and r.get("Designator"):
            if orient in (0, 2):
                self.texto(x + dx * 3, yv + 1.5, r["Designator"], fonte, "#000000", 0,
                           0 if orient == 0 else 2, tam)
            else:
                self.texto(x - 1.5, yv + dy * 3, r["Designator"], fonte, "#000000", 1,
                           0 if orient == 1 else 2, tam)

    def _rotulo(self, r, txt):
        x, yv = ponto(r)
        self.texto(x, yv, txt, r.get("FontID", 1), cor(r.get("Color")),
                   int(r.get("Orientation", 0)), int(r.get("Justification", 0)))

    def r4(self, r, *_):  # texto livre
        self._rotulo(r, self.resolver(r.get("Text", "")))

    def r25(self, r, *_):  # net label
        self._rotulo(r, r.get("Text", ""))

    def r34(self, r, comp, _params):  # designador
        if booleano(r, "IsHidden"):
            return
        txt = r.get("Text", "")
        if comp and int(comp.get("PartCount", 1)) > 2:
            txt += chr(64 + int(comp.get("CurrentPartId", 1)))
        self._rotulo(r, txt)

    def r41(self, r, comp, params):  # parametro
        if booleano(r, "IsHidden") or "OwnerIndex" not in r:
            return
        self._rotulo(r, self.resolver(r.get("Text", ""), params))

    def r32(self, r, *_):  # nome do simbolo de folha
        self._rotulo(r, r.get("Text", ""))

    def r33(self, r, *_):  # arquivo do simbolo de folha
        self._rotulo(r, r.get("Text", ""))

    def r22(self, r, *_):  # no-ERC
        x, yv = ponto(r)
        c = cor(r.get("Color"), "#ff0000")
        for a, b in (((-3, -3), (3, 3)), ((-3, 3), (3, -3))):
            self.linha([(x + a[0], yv + a[1]), (x + b[0], yv + b[1])], c, 0.8)

    def r43(self, r, *_):  # diretiva (bandeirinha com o nome)
        x, yv = ponto(r)
        c = cor(r.get("Color"), "#ff0000")
        self.linha([(x, yv), (x, yv + 10)], c, 0.8)
        self.linha([(x, yv + 10), (x + 4, yv + 14), (x + 4, yv + 6), (x, yv + 10)], c, 0.8, fechado=True)
        self.texto(x + 6, yv + 8, r.get("Name", ""), 1, c, 0, 0, 7)

    def r17(self, r, *_):  # power port
        x, yv = ponto(r)
        orient = int(r.get("Orientation", 0)) % 4
        estilo = int(r.get("Style", 0))
        c = cor(r.get("Color"), "#000080")
        dx, dy = ((1, 0), (0, 1), (-1, 0), (0, -1))[orient]
        px, py = -dy, dx  # perpendicular

        def p(ao_longo, de_lado):
            return (x + dx * ao_longo + px * de_lado, yv + dy * ao_longo + py * de_lado)

        if estilo in (4, 5, 6):  # terras
            self.linha([p(0, 0), p(10, 0)], c)
            if estilo == 4:
                for k, meia in enumerate((10, 7, 4, 1)):
                    self.linha([p(10 + 3 * k, -meia), p(10 + 3 * k, meia)], c)
            elif estilo == 5:
                self.linha([p(10, -10), p(10, 10), p(20, 0)], c, fechado=True)
            else:
                self.linha([p(10, -10), p(10, 10)], c)
                for k in (-10, 0, 10):
                    self.linha([p(10, k), p(16, k - 5)], c)
            fim = 24
        elif estilo == 0:  # circulo
            self.linha([p(0, 0), p(6, 0)], c)
            cx, cy = p(8, 0)
            self.out.append(f'<circle cx="{cx:.2f}" cy="{self.y(cy):.2f}" r="2" fill="none" '
                            f'stroke="{c}"/>')
            fim = 12
        elif estilo == 1:  # seta
            self.linha([p(0, 0), p(6, 0)], c)
            self.linha([p(6, -3), p(6, 3), p(10, 0)], c, fechado=True)
            fim = 12
        elif estilo == 3:  # onda
            self.linha([p(0, 0), p(10, 0)], c)
            self.linha([p(10, -6), p(12, -3), p(10, 0), p(12, 3), p(10, 6)], c)
            fim = 15
        else:  # 2 = barra (e os demais)
            self.linha([p(0, 0), p(10, 0)], c)
            self.linha([p(10, -10), p(10, 10)], c)
            fim = 13
        if booleano(r, "ShowNetName") and r.get("Text"):
            tx, ty = p(fim, 0)
            just = {0: 3, 1: 1, 2: 5, 3: 7}[orient]
            self.texto(tx, ty, r["Text"], r.get("FontID", 1), c, 0, just)

    def r18(self, r, *_):  # porta
        x, yv = ponto(r)
        larg = num(r, "Width", 50)
        meia = num(r, "Height", 10) / 2
        estilo = r.get("Style", "0")
        estilo = int(estilo) if estilo.isdigit() else 0
        traco, fundo = cor(r.get("Color"), "#800000"), cor(r.get("AreaColor"), "#ffff80")
        vertical = estilo in (4, 5, 6, 7)
        bico = meia
        # forma: 0/4 sem ponta, 1/5 esquerda/cima, 2/6 direita/baixo, 3/7 as duas
        esq = estilo in (1, 3, 5, 7)
        dir_ = estilo in (2, 3, 6, 7)
        if not vertical:
            pts = [(x + (bico if esq else 0), yv + meia), (x + larg - (bico if dir_ else 0), yv + meia),
                   (x + larg, yv), (x + larg - (bico if dir_ else 0), yv - meia),
                   (x + (bico if esq else 0), yv - meia), (x, yv)]
            if not dir_:
                pts[2] = (x + larg, yv + meia)
                pts.insert(3, (x + larg, yv - meia))
            if not esq:
                pts[-1] = (x, yv - meia)
                pts.append((x, yv + meia))
            self.linha(pts, traco, 1.0, fechado=True, preench=fundo)
            just = {"1": 3, "2": 5}.get(r.get("Alignment", "0"), 4)
            tx = {3: x + 3, 5: x + larg - 3}.get(just, x + larg / 2)
            self.texto(tx, yv, r.get("Name", ""), r.get("FontID", 1),
                       cor(r.get("TextColor"), traco), 0, just)
        else:
            pts = [(x - meia, yv), (x + meia, yv), (x + meia, yv + larg), (x - meia, yv + larg)]
            self.linha(pts, traco, 1.0, fechado=True, preench=fundo)
            self.texto(x, yv + larg / 2, r.get("Name", ""), r.get("FontID", 1),
                       cor(r.get("TextColor"), traco), 1, 4)

    def r15(self, r, *_):  # simbolo de folha
        x, yv = ponto(r)
        w, h = num(r, "XSize"), num(r, "YSize")
        self.out.append(
            f'<rect x="{x:.2f}" y="{self.y(yv):.2f}" width="{w:.2f}" height="{h:.2f}" '
            f'fill="{cor(r.get("AreaColor")) if booleano(r, "IsSolid") else "none"}" '
            f'stroke="{cor(r.get("Color"))}" stroke-width="1"/>')

    def r16(self, r, *_):  # entrada do simbolo de folha
        dono = int(r["OwnerIndex"])
        sim = self.recs[dono]
        x, yv = ponto(sim)
        w, h = num(sim, "XSize"), num(sim, "YSize")
        lado = int(r.get("Side", 0))
        dist = num(r, "DistanceFromTop") * 10
        traco, fundo = cor(r.get("Color"), "#800000"), cor(r.get("AreaColor"), "#ffff80")
        if lado in (0, 1):
            ey = yv - dist
            ex = x if lado == 0 else x + w
            s = 1 if lado == 0 else -1
            pts = [(ex, ey + 3), (ex + s * 12, ey + 3), (ex + s * 15, ey), (ex + s * 12, ey - 3), (ex, ey - 3)]
            self.linha(pts, traco, 0.8, fechado=True, preench=fundo)
            self.texto(ex + s * 18, ey, r.get("Name", ""), r.get("TextFontID", 1),
                       cor(r.get("TextColor"), traco), 0, 3 if lado == 0 else 5)
        else:
            ex = x + dist
            ey = yv if lado == 2 else yv - h
            s = -1 if lado == 2 else 1
            pts = [(ex - 3, ey), (ex - 3, ey + s * 12), (ex, ey + s * 15), (ex + 3, ey + s * 12), (ex + 3, ey)]
            self.linha(pts, traco, 0.8, fechado=True, preench=fundo)
            self.texto(ex, ey + s * 18, r.get("Name", ""), r.get("TextFontID", 1),
                       cor(r.get("TextColor"), traco), 1, 5 if lado == 2 else 3)


def folha_svg(caminho, **kw):
    return Folha(caminho, **kw).desenhar().svg()


# ------------------------------------------------------------------ pacote

def _data_do_commit(caminho):
    try:
        saida = subprocess.run(["git", "log", "-1", "--format=%cs", "--", caminho],
                               capture_output=True, text=True, check=True).stdout.strip()
    except Exception:
        return ""
    if not saida:
        return ""
    ano, mes, dia = saida.split("-")
    return f"{dia}/{mes}/{ano}"


def _converter(svg, destino, largura_px=None):
    """SVG -> PNG/PDF. rsvg-convert no CI; Inkscape serve na maquina de quem testa."""
    formato = destino.rsplit(".", 1)[-1]
    if shutil.which("rsvg-convert"):
        cmd = ["rsvg-convert", "-f", formato, "-o", destino]
        if largura_px:
            cmd += ["-w", str(largura_px), "-b", "white"]
        cmd.append(svg)
    elif shutil.which("inkscape"):
        cmd = ["inkscape", svg, f"--export-type={formato}", f"--export-filename={destino}"]
        if largura_px:
            cmd += [f"--export-width={largura_px}", "--export-background=white"]
    else:
        raise SystemExit("ERRO: precisa de rsvg-convert (librsvg2-bin) ou inkscape "
                         "para converter o esquema")
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def gerar(folhas, dir_saida, pdf, largura_png=2400):
    """Desenha todas as folhas em dir_saida (SVG + PNG) e junta num PDF.

    A ordem e o numero de folha que o proprio .SchDoc guarda (SheetNumber).
    Devolve [{numero, nome, arquivo, svg, png}] na ordem das folhas.
    """
    os.makedirs(dir_saida, exist_ok=True)
    lidas = []
    for caminho in folhas:
        doc = {r.get("Name", "").lower(): r.get("Text", "")
               for r in registros(caminho)
               if r.get("RECORD") == "41" and "OwnerIndex" not in r}
        numero = int(doc["sheetnumber"]) if doc.get("sheetnumber", "").isdigit() else 999
        lidas.append((numero, caminho))
    lidas.sort()

    saida, pdfs = [], []
    for ordem, (numero, caminho) in enumerate(lidas, 1):
        base = os.path.basename(caminho).rsplit(".", 1)[0]
        # 'ALLPRINT-HEAD-BOARD-769120-STEP-MOTOR-SLOTS' -> 'STEP-MOTOR-SLOTS';
        # o corte e no numero Dextro, porque o prefixo nem sempre tem 4 hifens
        # ('ALLPRINT-CAPBOARD-677512-HEAD-BOARD-COMM' -> 'HEAD-BOARD-COMM').
        m = re.match(r"^.*?-\d{6}-(.+)$", base)
        nome = m.group(1) if m else base
        rotulo = f"{ordem:02d}-{nome}"
        svg = os.path.join(dir_saida, rotulo + ".svg")
        with open(svg, "w", encoding="utf-8") as fp:
            fp.write(Folha(caminho, data=_data_do_commit(caminho),
                           numero=ordem, total=len(lidas)).desenhar().svg())
        png = os.path.join(dir_saida, rotulo + ".png")
        _converter(svg, png, largura_png)
        pdf_folha = os.path.join(dir_saida, rotulo + ".pdf")
        _converter(svg, pdf_folha)
        pdfs.append(pdf_folha)
        saida.append({"numero": ordem, "nome": nome, "arquivo": os.path.basename(caminho),
                      "svg": os.path.basename(svg), "png": os.path.basename(png)})

    os.makedirs(os.path.dirname(pdf) or ".", exist_ok=True)
    subprocess.run(["pdfunite", *pdfs, pdf], check=True)
    for arq in pdfs:
        os.remove(arq)
    return saida


if __name__ == "__main__":
    import argparse
    import glob

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folhas", nargs="*", help="padrao: *.SchDoc do diretorio corrente")
    ap.add_argument("--out", default="build/esquema")
    ap.add_argument("--pdf", default="build/esquema/esquema.pdf")
    args = ap.parse_args()
    for f in gerar(args.folhas or sorted(glob.glob("*.SchDoc")), args.out, args.pdf):
        print(f"{f['numero']:2d}  {f['nome']:20s} {f['png']}")
