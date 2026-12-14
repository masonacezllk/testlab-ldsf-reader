from ldsf_api import ldsf_read_fun, read_ldsf
import numpy as np
from matplotlib import pyplot as plt

# 设置优先使用的中文字体列表，Matplotlib会按顺序查找第一个可用的
plt.rcParams['font.sans-serif'] = ['Microsoft YaHei', 'PingFang SC', 'WenQuanYi Micro Hei', 'SimHei']
# 解决负号 '-' 显示为方块的问题
plt.rcParams['axes.unicode_minus'] = False

data = ldsf_read_fun('example.ldsf')
c = data["C1"]
x = np.linspace(0, len(c.values)/c.sample_rate, len(c.values))
plt.plot(x, c.values)
plt.xlabel('s')
plt.ylabel(c.unit)
plt.legend([c.name])
plt.show()

print('ok')