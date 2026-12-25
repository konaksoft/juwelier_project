"""Excel ve CSV çıktısında kullanıcı metni formül olarak çalışmaz."""


def plain_cells(workbook):
    """'=' ile başlayan metinleri formül değil yazı yapar. Kaydetmeden hemen önce çağrılır."""
    for sheet in workbook.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == 'f':
                    cell.data_type = 's'
    return workbook


def csv_text(value):
    """Formül sayılacak metnin başına tırnak koyar; sayılar olduğu gibi kalır."""
    if isinstance(value, str) and value[:1] in ('=', '+', '-', '@', '\t', '\r'):
        try:
            float(value.replace(',', '.'))
        except ValueError:
            return value if value == '-' else "'" + value
    return value
