# -*- coding: utf-8 -*-
"""Four offline desktop tools; Windows XP-compatible Python / Tk UI."""
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from worker import FIELDS, TOOLS, run

HELP = {
    'standard': '普通唛头：按客户简称判断 Kmart / Target，Kmart 再按销售合同判断 AU / NZ。\n必填表头：销售合同、客户合同、客户简称、中文品名、产品编号、英文品名、合同数量、单箱。',
    'cambodia': '柬埔寨唛头：按表头名称读取数据，销售合同包含 NZ 时使用 NZ 模板，其余使用 AU 模板。\n必填表头：销售合同、客户合同、中文品名、产品编号、英文品名、单箱（或装量）、箱数。',
    'christmas': '柬埔寨圣诞唛头：优先读取“汇总”工作表，按 AU / NZ / Target 模板生成。\n自动匹配内置 KEYCODE 红色行对照表；未匹配项会写入生成说明，请检查后再使用。',
    'home040': '040 部门圣诞唛头：优先读取“汇总”工作表，按 AU / NZ / TG 模板生成。\n标题固定保留 CHRISTMAS HOME，尺寸、毛重按订单填写；模板没有净重、体积填入位置。',
}


class Application:
    def __init__(self, mode):
        self.mode, self.title = mode, TOOLS[mode][0]
        self.root = tk.Tk()
        self.root.title(self.title)
        icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'app.ico')
        if os.path.isfile(icon):
            self.root.iconbitmap(icon)
        self.root.geometry('830x645')
        self.root.minsize(730, 600)
        self.root.configure(bg='#f4f6f8')
        self.root.option_add('*Font', ('Microsoft YaHei', 10))
        style = ttk.Style(self.root)
        style.theme_use('clam')
        style.configure('TFrame', background='#f4f6f8')
        style.configure('TLabel', background='#f4f6f8', foreground='#263345')
        style.configure('TButton', padding=(12, 6))
        style.configure('Accent.TButton', background='#216e66', foreground='white', padding=(20, 9))
        style.map('Accent.TButton', background=[('active', '#19574f'), ('disabled', '#b2c6c3')])
        style.configure('Title.TLabel', font=('Microsoft YaHei', 20, 'bold'))
        style.configure('Muted.TLabel', foreground='#637181')
        self.source, self.destination = tk.StringVar(), tk.StringVar()
        profile = os.path.expanduser('~')
        self.destination.set(os.path.join(profile, 'Documents' if os.path.isdir(os.path.join(profile, 'Documents')) else 'My Documents', '唛头输出'))
        self.status = tk.StringVar(value='准备就绪 · 内置模板已准备好')
        self.events = queue.Queue()
        self.busy, self.last_folder = False, None
        self.chosen = []
        self.controls = []
        body = ttk.Frame(self.root, padding=24)
        body.pack(fill='both', expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(10, weight=1)
        ttk.Label(body, text=self.title, style='Title.TLabel').grid(row=0, column=0, sticky='w')
        ttk.Label(body, text='离线使用  ·  支持 XLS / XLSX 数据表  ·  生成 XLSX 唛头', style='Muted.TLabel').grid(row=1, column=0, pady=(4, 18), sticky='w')
        self.path_row(body, 2, '1  选择数据表', self.source, self.choose_source, '选择 Excel')
        self.path_row(body, 3, '2  结果保存位置', self.destination, self.choose_destination, '选择文件夹')
        ttk.Label(body, text='3  文件名设置（可选）').grid(row=4, column=0, pady=(14, 2), sticky='w')
        ttk.Label(body, text='不添加字段时沿用网站默认命名；添加后可用上移／下移调整顺序。', style='Muted.TLabel').grid(row=5, column=0, sticky='w')
        naming = ttk.Frame(body)
        naming.grid(row=6, column=0, sticky='ew', pady=(8, 8))
        naming.columnconfigure(0, weight=1)
        self.names = tk.Listbox(naming, height=3, exportselection=False, relief='solid', bd=1, activestyle='none', selectbackground='#216e66')
        self.names.grid(row=0, column=0, rowspan=2, sticky='nsew')
        controls = ttk.Frame(naming)
        controls.grid(row=0, column=1, rowspan=2, padx=(12, 0), sticky='n')
        self.field = ttk.Combobox(controls, values=[label for key, label in FIELDS], state='readonly', width=12)
        self.field.current(0)
        self.field.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 6))
        for i, (label, action) in enumerate([('添加', self.add_field), ('移除', self.remove_field), ('上移', lambda: self.move_field(-1)), ('下移', lambda: self.move_field(1))]):
            button = ttk.Button(controls, text=label, command=action, width=7)
            button.grid(row=1 + i // 2, column=i % 2, padx=2, pady=2)
            self.controls.append(button)
        ttk.Label(body, text=HELP[mode], wraplength=770, justify='left', style='Muted.TLabel').grid(row=7, column=0, sticky='ew', pady=(0, 12))
        actions = ttk.Frame(body)
        actions.grid(row=8, column=0, sticky='ew')
        self.start = ttk.Button(actions, text='开始生成', style='Accent.TButton', command=self.generate)
        self.start.pack(side='left')
        self.open_button = ttk.Button(actions, text='打开结果文件夹', command=self.open_result, state='disabled')
        self.open_button.pack(side='left', padx=10)
        self.progress = ttk.Progressbar(actions, mode='indeterminate', length=170)
        self.progress.pack(side='right', padx=4)
        ttk.Label(body, textvariable=self.status).grid(row=9, column=0, sticky='w', pady=(12, 6))
        self.details = tk.Text(body, height=5, wrap='word', bg='white', fg='#364351', relief='solid', bd=1, state='disabled')
        self.details.grid(row=10, column=0, sticky='nsew')
        ttk.Label(body, text='输入文件保留原样；每批结果单独保存 Excel、ZIP 和生成说明。', style='Muted.TLabel').grid(row=11, column=0, sticky='w', pady=(8, 0))
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.root.after(120, self.poll)

    def path_row(self, body, row, label, variable, command, button_text):
        frame = ttk.Frame(body)
        frame.grid(row=row, column=0, sticky='ew', pady=6)
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text=label, width=16).grid(row=0, column=0, sticky='w')
        entry = ttk.Entry(frame, textvariable=variable)
        entry.grid(row=0, column=1, sticky='ew', padx=(0, 10))
        button = ttk.Button(frame, text=button_text, command=command, width=12)
        button.grid(row=0, column=2)
        self.controls.extend([entry, button])

    def choose_source(self):
        path = filedialog.askopenfilename(parent=self.root, title='选择唛头数据表', filetypes=[('Excel 数据表', '*.xls *.xlsx *.xlsm *.xltx *.xltm')])
        if path:
            self.source.set(path)

    def choose_destination(self):
        path = filedialog.askdirectory(parent=self.root, title='选择结果保存文件夹', mustexist=True)
        if path:
            self.destination.set(path)

    def refresh_fields(self, index=None):
        self.names.delete(0, 'end')
        for number, key in enumerate(self.chosen, 1):
            self.names.insert('end', '{}. {}'.format(number, dict(FIELDS)[key]))
        if index is not None and self.chosen:
            self.names.selection_set(max(0, min(index, len(self.chosen) - 1)))

    def add_field(self):
        key = FIELDS[self.field.current()][0]
        if key not in self.chosen:
            self.chosen.append(key)
            self.refresh_fields(len(self.chosen) - 1)

    def remove_field(self):
        selected = self.names.curselection()
        if selected:
            self.chosen.pop(selected[0])
            self.refresh_fields(selected[0])

    def move_field(self, offset):
        selected = self.names.curselection()
        if selected:
            i = selected[0]
            j = i + offset
            if 0 <= j < len(self.chosen):
                self.chosen[i], self.chosen[j] = self.chosen[j], self.chosen[i]
                self.refresh_fields(j)

    def generate(self):
        if self.busy:
            return
        source, destination = self.source.get().strip(), self.destination.get().strip()
        if not os.path.isfile(source):
            messagebox.showerror(self.title, '请先选择有效的 Excel 文件。', parent=self.root)
            return
        if not destination:
            messagebox.showerror(self.title, '请选择结果保存文件夹。', parent=self.root)
            return
        fields = list(self.chosen)
        self.busy = True
        self.last_folder = None
        self.open_button.configure(state='disabled')
        for control in self.controls + [self.start]:
            control.configure(state='disabled')
        self.progress.start(15)
        self.status.set('正在读取数据并生成唛头，请稍候……')
        self.set_details('大批量订单需要一些时间，完成后会显示结果数量。')

        def work():
            try:
                self.events.put((True, run(self.mode, source, destination, fields)))
            except Exception as exc:
                self.events.put((False, str(exc)))
        thread = threading.Thread(target=work)
        thread.start()

    def poll(self):
        try:
            ok, result = self.events.get_nowait()
        except queue.Empty:
            self.root.after(120, self.poll)
            return
        self.busy = False
        self.progress.stop()
        for control in self.controls + [self.start]:
            control.configure(state='normal')
        if ok:
            self.last_folder = result['folder']
            self.open_button.configure(state='normal')
            issues = result['issues']
            if issues:
                self.status.set('生成 {} 份 Excel，另有 {} 条提示，请核对。'.format(result['count'], len(issues)))
            else:
                self.status.set('生成完成：{} 份 Excel。'.format(result['count']))
            self.set_details('保存位置：' + result['folder'] + '\n\n' + '\n'.join(issues or ['所有有效数据行已完成，可打开结果文件夹。']))
        else:
            self.status.set('未完成，请检查下方提示。')
            self.set_details(result)
            messagebox.showerror(self.title, result, parent=self.root)
        self.root.after(120, self.poll)

    def set_details(self, text):
        self.details.configure(state='normal')
        self.details.delete('1.0', 'end')
        self.details.insert('1.0', text)
        self.details.configure(state='disabled')

    def open_result(self):
        if self.last_folder:
            try:
                os.startfile(self.last_folder)
            except OSError as exc:
                messagebox.showerror(self.title, str(exc), parent=self.root)

    def close(self):
        if self.busy:
            messagebox.showinfo(self.title, '正在生成，请等待完成后关闭，以免结果不完整。', parent=self.root)
        else:
            self.root.destroy()


if __name__ == '__main__':
    mode = sys.argv[1] if len(sys.argv) > 1 else 'standard'
    if mode not in TOOLS:
        mode = 'standard'
    Application(mode).root.mainloop()
