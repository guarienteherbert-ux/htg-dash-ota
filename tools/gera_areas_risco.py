#!/usr/bin/env python3
"""Gera a base de áreas de risco para o aviso do HTG Dash ("Atenção, área de risco à frente"), a partir dos dados
abertos da Secretaria da Segurança Pública de SP (SSP-SP, Transparência > Consultas > Bases de Dados: "Veículos
subtraídos" e "Celulares subtraídos", uma planilha por ano, com latitude/longitude de cada ocorrência).

Entram só os ROUBOS (com violência ou ameaça) dos últimos 12 meses:
  - veículo roubado (DESCR_OCORRENCIA_VEICULO = Roubado), peso 1: o que importa para quem está dirigindo;
  - celular roubado em via pública, peso 0,3 (o "vidro aberto no semáforo" entra, o assalto a pé pesa menos).
Furto (carro estacionado, sem ninguém) não entra. Cada boletim conta uma vez.

As ocorrências são somadas em quadrículas de 0,003° (~330 m). Viram área de risco as quadrículas com pontuação acima
do limite (por padrão 8 por ano: 100 áreas no estado com 12, 291 com 8). O ponto da área é o centro
das ocorrências (não o canto da quadrícula). Nada pessoal sai daqui: só a posição média e a contagem.

Saída: CSV gzip, primeira linha "# ... AAAA-MM-DD", depois uma linha por área:  lat,lon,nivel,noite
  nivel = 1 (acima do limite), 2 (2x), 3 (4x ou mais)
  noite = % das ocorrências entre 18h e 6h (0-100)

uso: gera_areas_risco.py <saida.csv.gz> [--limite 8] [--pasta cache]
As planilhas baixadas ficam na pasta de cache (padrão: ao lado da saída, em ssp/): rodar de novo não baixa outra vez
as de anos fechados.
"""
import argparse, collections, datetime, gzip, math, os, re, sys, time, urllib.request, zipfile
import xml.etree.ElementTree as ET

BASE = 'https://www.ssp.sp.gov.br/assets/estatistica/transparencia/baseDados/'
FONTES = {  # nome: (caminho, aba)
    'veiculos': ('veiculosSub/VeiculosSubtraidos_{ano}.xlsx', 'VEICULOS_{ano}'),
    'celulares': ('celularesSub/CelularesSubtraidos_{ano}.xlsx', 'CELULAR_{ano}'),
}
CELL = 0.003
PESO_CELULAR = 0.3
NS = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
EXCEL0 = datetime.date(1899, 12, 30)


def baixa(url, dest, sempre):
    if os.path.exists(dest) and not sempre:
        return dest
    print('baixando', url, file=sys.stderr)
    tmp = dest + '.tmp'
    total = None
    for tentativa in range(8):  # o servidor da SSP às vezes para no meio: retoma de onde parou (Range)
        feito = os.path.getsize(tmp) if os.path.exists(tmp) else 0
        h = {'User-Agent': 'Mozilla/5.0 (htg-areas-risco)'}
        if feito:
            h['Range'] = f'bytes={feito}-'
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
                if feito and r.status != 206:
                    feito = 0  # não aceitou retomar: começa de novo
                if total is None:
                    cr = r.headers.get('Content-Range')
                    total = int(cr.split('/')[-1]) if cr else int(r.headers.get('Content-Length') or 0) + feito
                with open(tmp, 'ab' if feito else 'wb') as f:
                    while True:
                        b = r.read(1 << 20)
                        if not b:
                            break
                        f.write(b)
            if not total or os.path.getsize(tmp) >= total:
                os.replace(tmp, dest)
                return dest
        except Exception as e:
            print(f'  parou em {os.path.getsize(tmp) if os.path.exists(tmp) else 0} bytes ({e}); tentando de novo',
                  file=sys.stderr)
            time.sleep(5 * (tentativa + 1))
    raise RuntimeError('download não terminou')


def linhas(path, aba):
    """Lê uma aba do .xlsx em fluxo (sem openpyxl): devolve dicionários coluna -> valor."""
    z = zipfile.ZipFile(path)
    ss = []
    with z.open('xl/sharedStrings.xml') as f:
        for _, el in ET.iterparse(f):
            if el.tag == NS + 'si':
                ss.append(''.join(t.text or '' for t in el.iter(NS + 't')))
                el.clear()
    wb = z.read('xl/workbook.xml').decode()
    rels = z.read('xl/_rels/workbook.xml.rels').decode()
    m = re.search(r'<sheet name="%s"[^>]*r:id="([^"]+)"' % re.escape(aba), wb)
    if not m:
        raise RuntimeError(f'{path}: aba {aba} não existe')
    t = re.search(r'<Relationship[^>]*Id="%s"[^>]*>' % m.group(1), rels).group(0)
    alvo = re.search(r'Target="([^"]+)"', t).group(1).lstrip('/')
    alvo = alvo if alvo.startswith('xl/') else 'xl/' + alvo
    cab = None
    with z.open(alvo) as f:
        for _, el in ET.iterparse(f):
            if el.tag != NS + 'row':
                continue
            d = {}
            for c in el.findall(NS + 'c'):
                v = c.find(NS + 'v')
                x = v.text if v is not None else ''
                if c.get('t') == 's' and x:
                    x = ss[int(x)]
                d[re.sub(r'\d', '', c.get('r'))] = x
            el.clear()
            if cab is None:
                cab = d
                continue
            yield {cab[k]: v for k, v in d.items() if k in cab}


def data(v):
    try:
        return EXCEL0 + datetime.timedelta(days=int(float(v)))
    except (TypeError, ValueError):
        return None


def noite(v):
    try:
        h = float(v) * 24  # fração do dia no Excel
    except (TypeError, ValueError):
        return None
    return h >= 18 or h < 6


def coord(r):
    try:
        la, lo = float(r.get('LATITUDE')), float(r.get('LONGITUDE'))
    except (TypeError, ValueError):
        return None
    # dentro do estado de SP (aprox.); zero ou trocado = sem coordenada
    if not (-25.5 < la < -19.5 and -53.5 < lo < -44.0):
        return None
    return la, lo


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('saida')
    ap.add_argument('--limite', type=float, default=8.0)
    ap.add_argument('--pasta')
    a = ap.parse_args()
    pasta = a.pasta or os.path.join(os.path.dirname(os.path.abspath(a.saida)), 'ssp')
    os.makedirs(pasta, exist_ok=True)
    hoje = datetime.date.today()
    desde = hoje - datetime.timedelta(days=365)
    celulas = collections.defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0])  # peso, soma lat, soma lon, peso noite, n
    vistos = set()
    ultimo = None
    for fonte, (cam, aba) in FONTES.items():
        for ano in (hoje.year - 1, hoje.year):
            url = BASE + cam.format(ano=ano)
            dest = os.path.join(pasta, os.path.basename(url))
            try:
                baixa(url, dest, sempre=(ano == hoje.year and (not os.path.exists(dest)
                                                                   or time.time() - os.path.getmtime(dest) > 86400)))
            except Exception as e:
                print(f'  {fonte} {ano}: não baixou ({e})', file=sys.stderr)
                continue
            n = usados = 0
            for r in linhas(dest, aba.format(ano=ano)):
                n += 1
                if fonte == 'veiculos':
                    if r.get('DESCR_OCORRENCIA_VEICULO') != 'Roubado':
                        continue
                    peso = 1.0
                else:
                    if not (r.get('RUBRICA') or '').startswith('Roubo') or r.get('DESCR_TIPOLOCAL') != 'Via Pública':
                        continue
                    peso = PESO_CELULAR
                d = data(r.get('DATA_OCORRENCIA_BO'))
                if d is None or d < desde or d > hoje:
                    continue
                chave = (fonte, r.get('ID_DELEGACIA'), r.get('ANO_BO'), r.get('NUM_BO'))
                if chave in vistos:
                    continue
                p = coord(r)
                if p is None:
                    continue
                vistos.add(chave)
                usados += 1
                ultimo = max(ultimo or d, d)
                c = celulas[(math.floor(p[0] / CELL), math.floor(p[1] / CELL))]
                c[0] += peso
                c[1] += p[0] * peso
                c[2] += p[1] * peso
                if noite(r.get('HORA_OCORRENCIA')):
                    c[3] += peso
                c[4] += 1
            print(f'  {fonte} {ano}: {n} linhas, {usados} roubos no período', file=sys.stderr)
    areas = []
    for c in celulas.values():
        if c[0] < a.limite:
            continue
        nivel = 3 if c[0] >= 4 * a.limite else 2 if c[0] >= 2 * a.limite else 1
        areas.append((round(c[1] / c[0], 5), round(c[2] / c[0], 5), nivel, round(100 * c[3] / c[0])))
    areas.sort()
    if len(areas) < 50:
        raise SystemExit(f'só {len(areas)} áreas: a planilha mudou? nada gravado')
    with gzip.open(a.saida, 'wt', encoding='ascii') as f:
        f.write(f'# areas de risco SSP-SP (dados abertos; roubos de {desde} a {ultimo}) {time.strftime("%Y-%m-%d")}\n')
        for x in areas:
            f.write('%s,%s,%d,%d\n' % x)
    por = collections.Counter(x[2] for x in areas)
    print(f'{len(areas)} áreas (nível 1: {por[1]}, 2: {por[2]}, 3: {por[3]}) de {len(celulas)} quadrículas com roubo;'
          f' gravado em {a.saida}', file=sys.stderr)


if __name__ == '__main__':
    main()
