#define PY_SSIZE_T_CLEAN
#define NPY_NO_DEPRECATED_API NPY_1_7_API_VERSION
#include <Python.h>
#include <numpy/arrayobject.h>
#include <math.h>
#include <string.h>

static npy_intp centroid_positive_range(
    const double *mz,
    const double *intensity,
    npy_intp start,
    npy_intp end,
    double *out_mz,
    double *out_intensity,
    npy_intp out_count
) {
    npy_intp n = end - start;
    npy_intp last;
    npy_intp i;
    if (n <= 0) {
        return out_count;
    }
    if (n == 1) {
        double y = intensity[start];
        if (y > 0.0) {
            out_mz[out_count] = mz[start];
            out_intensity[out_count] = y;
            out_count += 1;
        }
        return out_count;
    }
    if (n == 2) {
        double y0 = intensity[start];
        double y1 = intensity[start + 1];
        double area = y0 + y1;
        if (area > 0.0) {
            out_mz[out_count] = ((mz[start] * y0) + (mz[start + 1] * y1)) / area;
            out_intensity[out_count] = area;
            out_count += 1;
        }
        return out_count;
    }

    last = end - 1;
    i = start;
    while (i <= last) {
        double apex_y = intensity[i];
        double prev_y;
        double next_y;
        npy_intp plateau_start;
        npy_intp plateau_end;
        npy_intp apex;
        npy_intp left;
        npy_intp right;
        double area;
        double weighted_mz;
        npy_intp point_count;
        npy_intp j;
        double centroid_mz;

        if (apex_y <= 0.0) {
            i += 1;
            continue;
        }
        prev_y = i > start ? intensity[i - 1] : 0.0;
        next_y = i < last ? intensity[i + 1] : 0.0;
        if (apex_y < prev_y || apex_y < next_y) {
            i += 1;
            continue;
        }

        plateau_start = i;
        plateau_end = i;
        if (i < last && apex_y == next_y) {
            while (plateau_end < last && intensity[plateau_end + 1] == apex_y) {
                plateau_end += 1;
            }
            next_y = plateau_end < last ? intensity[plateau_end + 1] : 0.0;
        }
        if (apex_y <= prev_y || apex_y <= next_y) {
            i = plateau_end + 1;
            continue;
        }
        apex = (plateau_start + plateau_end) / 2;

        left = apex;
        while (left > start) {
            prev_y = intensity[left - 1];
            if (prev_y <= intensity[left]) {
                left -= 1;
                continue;
            }
            break;
        }

        right = apex;
        while (right < last) {
            next_y = intensity[right + 1];
            if (next_y <= intensity[right]) {
                right += 1;
                continue;
            }
            break;
        }

        area = 0.0;
        weighted_mz = 0.0;
        point_count = 0;
        for (j = left; j <= right; j += 1) {
            double y = intensity[j];
            if (y > 0.0) {
                area += y;
                weighted_mz += mz[j] * y;
                point_count += 1;
            }
        }
        if (area <= 0.0) {
            npy_intp next_i = right + 1;
            i = i + 1 > next_i ? i + 1 : next_i;
            continue;
        }

        centroid_mz = weighted_mz / area;
        if (point_count == 1) {
            centroid_mz = mz[apex];
        } else if (point_count >= 3 && start < apex && apex < last) {
            double x1 = mz[apex - 1];
            double x2 = mz[apex];
            double x3 = mz[apex + 1];
            double y1_raw = intensity[apex - 1];
            double y2_raw = intensity[apex];
            double y3_raw = intensity[apex + 1];
            if (y1_raw > 0.0 && y2_raw > 0.0 && y3_raw > 0.0 && x1 != x2 && x2 != x3 && x1 != x3) {
                double y1 = log(y1_raw);
                double y2 = log(y2_raw);
                double y3 = log(y3_raw);
                double denom = (x1 - x2) * (x1 - x3) * (x2 - x3);
                if (denom != 0.0) {
                    double a = (x3 * (y2 - y1) + x2 * (y1 - y3) + x1 * (y3 - y2)) / denom;
                    if (a < 0.0) {
                        double b = (
                            x3 * x3 * (y1 - y2)
                            + x2 * x2 * (y3 - y1)
                            + x1 * x1 * (y2 - y3)
                        ) / denom;
                        double center = -b / (2.0 * a);
                        double low = x1 < x3 ? x1 : x3;
                        double high = x3 > x1 ? x3 : x1;
                        if (low <= center && center <= high) {
                            centroid_mz = center;
                        }
                    }
                }
            }
        }

        out_mz[out_count] = centroid_mz;
        out_intensity[out_count] = area;
        out_count += 1;
        {
            npy_intp next_i = right + 1;
            i = i + 1 > next_i ? i + 1 : next_i;
        }
    }
    return out_count;
}

static PyObject *centroid_profile(PyObject *self, PyObject *args) {
    PyObject *mz_object;
    PyObject *intensity_object;
    double max_gap_da;
    double gap_ppm;
    double gap_bin_size_da;
    PyArrayObject *mz_array = NULL;
    PyArrayObject *intensity_array = NULL;
    double *out_mz_buffer = NULL;
    double *out_intensity_buffer = NULL;
    npy_intp count;
    npy_intp start;
    npy_intp idx;
    npy_intp out_count = 0;
    int use_fixed_gap;
    npy_intp current_bin = -1;
    double current_threshold;
    PyArrayObject *out_mz_array = NULL;
    PyArrayObject *out_intensity_array = NULL;
    npy_intp output_shape[1];
    PyObject *result = NULL;

    if (!PyArg_ParseTuple(args, "OOddd", &mz_object, &intensity_object, &max_gap_da, &gap_ppm, &gap_bin_size_da)) {
        return NULL;
    }
    mz_array = (PyArrayObject *)PyArray_FROM_OTF(mz_object, NPY_DOUBLE, NPY_ARRAY_IN_ARRAY);
    intensity_array = (PyArrayObject *)PyArray_FROM_OTF(intensity_object, NPY_DOUBLE, NPY_ARRAY_IN_ARRAY);
    if (mz_array == NULL || intensity_array == NULL) {
        goto cleanup;
    }
    if (PyArray_NDIM(mz_array) != 1 || PyArray_NDIM(intensity_array) != 1) {
        PyErr_SetString(PyExc_ValueError, "m/z and intensity arrays must be one-dimensional");
        goto cleanup;
    }
    count = PyArray_SIZE(mz_array) < PyArray_SIZE(intensity_array) ? PyArray_SIZE(mz_array) : PyArray_SIZE(intensity_array);
    if (count > 0) {
        out_mz_buffer = (double *)PyMem_Malloc((size_t)count * sizeof(double));
        out_intensity_buffer = (double *)PyMem_Malloc((size_t)count * sizeof(double));
        if (out_mz_buffer == NULL || out_intensity_buffer == NULL) {
            PyErr_NoMemory();
            goto cleanup;
        }
    }

    if (count > 0) {
        const double *mz = (const double *)PyArray_DATA(mz_array);
        const double *intensity = (const double *)PyArray_DATA(intensity_array);
        start = 0;
        while (start < count && intensity[start] <= 0.0) {
            start += 1;
        }
        use_fixed_gap = max_gap_da > 0.0;
        current_threshold = use_fixed_gap ? max_gap_da : 0.0;
        idx = start + 1;
        while (idx < count) {
            double y = intensity[idx];
            if (y <= 0.0) {
                out_count = centroid_positive_range(
                    mz, intensity, start, idx, out_mz_buffer, out_intensity_buffer, out_count
                );
                idx += 1;
                while (idx < count && intensity[idx] <= 0.0) {
                    idx += 1;
                }
                start = idx;
                idx = start + 1;
                continue;
            }
            {
                double left_mz = mz[idx - 1];
                double right_mz = mz[idx];
                double threshold_da;
                if (use_fixed_gap) {
                    threshold_da = current_threshold;
                } else if (gap_ppm > 0.0) {
                    double mid_mz = (left_mz + right_mz) * 0.5;
                    if (gap_bin_size_da > 0.0) {
                        npy_intp bin_index = (npy_intp)floor(mid_mz / gap_bin_size_da);
                        if (bin_index != current_bin) {
                            current_bin = bin_index;
                            current_threshold = ((bin_index * gap_bin_size_da) + (gap_bin_size_da * 0.5)) * gap_ppm * 1e-6;
                        }
                        threshold_da = current_threshold;
                    } else {
                        threshold_da = mid_mz * gap_ppm * 1e-6;
                    }
                } else {
                    threshold_da = 0.0;
                }
                if (threshold_da > 0.0 && right_mz - left_mz > threshold_da) {
                    out_count = centroid_positive_range(
                        mz, intensity, start, idx, out_mz_buffer, out_intensity_buffer, out_count
                    );
                    start = idx;
                }
            }
            idx += 1;
        }
        if (start < count) {
            out_count = centroid_positive_range(
                mz, intensity, start, count, out_mz_buffer, out_intensity_buffer, out_count
            );
        }
    }

    output_shape[0] = out_count;
    out_mz_array = (PyArrayObject *)PyArray_SimpleNew(1, output_shape, NPY_DOUBLE);
    out_intensity_array = (PyArrayObject *)PyArray_SimpleNew(1, output_shape, NPY_DOUBLE);
    if (out_mz_array == NULL || out_intensity_array == NULL) {
        goto cleanup;
    }
    if (out_count > 0) {
        memcpy(PyArray_DATA(out_mz_array), out_mz_buffer, (size_t)out_count * sizeof(double));
        memcpy(PyArray_DATA(out_intensity_array), out_intensity_buffer, (size_t)out_count * sizeof(double));
    }
    result = PyTuple_Pack(2, (PyObject *)out_mz_array, (PyObject *)out_intensity_array);

cleanup:
    Py_XDECREF(mz_array);
    Py_XDECREF(intensity_array);
    Py_XDECREF(out_mz_array);
    Py_XDECREF(out_intensity_array);
    PyMem_Free(out_mz_buffer);
    PyMem_Free(out_intensity_buffer);
    return result;
}

static PyMethodDef methods[] = {
    {"centroid_profile", centroid_profile, METH_VARARGS, "Centroid a sparse profile using strict serial float64 arithmetic."},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    "_centroid_accel",
    NULL,
    -1,
    methods
};

PyMODINIT_FUNC PyInit__centroid_accel(void) {
    PyObject *module_object = PyModule_Create(&module);
    if (module_object == NULL) {
        return NULL;
    }
    import_array();
    return module_object;
}
