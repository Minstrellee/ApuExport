#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <math.h>
#include <stdlib.h>

/* Paper-style 2D profile centroiding for Thermo RAW scans. */
static PyObject *centroid2d(PyObject *self, PyObject *args) {
    PyObject *mz_object = NULL, *intensity_object = NULL;
    PyObject *mz_sequence = NULL, *intensity_sequence = NULL, *result = NULL;
    double *mz = NULL, *intensity = NULL;
    Py_ssize_t n_mz, n_intensity, count, i;

    if (!PyArg_ParseTuple(args, "OO:centroid2d", &mz_object, &intensity_object)) {
        return NULL;
    }
    mz_sequence = PySequence_Fast(mz_object, "m/z values must be a sequence");
    intensity_sequence = PySequence_Fast(intensity_object, "intensity values must be a sequence");
    if (mz_sequence == NULL || intensity_sequence == NULL) {
        Py_XDECREF(mz_sequence);
        Py_XDECREF(intensity_sequence);
        return NULL;
    }
    n_mz = PySequence_Fast_GET_SIZE(mz_sequence);
    n_intensity = PySequence_Fast_GET_SIZE(intensity_sequence);
    count = n_mz < n_intensity ? n_mz : n_intensity;
    result = PyList_New(0);
    if (result == NULL) goto cleanup;
    if (count <= 0) goto cleanup;

    mz = (double *)PyMem_Malloc((size_t)count * sizeof(double));
    intensity = (double *)PyMem_Malloc((size_t)count * sizeof(double));
    if (mz == NULL || intensity == NULL) {
        PyErr_NoMemory();
        goto cleanup;
    }
    for (i = 0; i < count; ++i) {
        PyObject *mz_value = PySequence_Fast_GET_ITEM(mz_sequence, i);
        PyObject *intensity_value = PySequence_Fast_GET_ITEM(intensity_sequence, i);
        mz[i] = PyFloat_AsDouble(mz_value);
        intensity[i] = PyFloat_AsDouble(intensity_value);
        if (PyErr_Occurred()) goto cleanup;
    }

    i = 0;
    while (i < count) {
        Py_ssize_t previous, following, plateau_end, apex, left, right, point;
        double apex_y, area, weighted_mz, center;
        int point_count;
        if (intensity[i] <= 0.0) { ++i; continue; }
        previous = i > 0 ? i - 1 : -1;
        following = i + 1 < count ? i + 1 : -1;
        if ((previous >= 0 && intensity[i] < intensity[previous]) ||
            (following >= 0 && intensity[i] < intensity[following])) { ++i; continue; }
        apex_y = intensity[i];
        plateau_end = i;
        while (plateau_end + 1 < count && intensity[plateau_end + 1] == apex_y) ++plateau_end;
        following = plateau_end + 1 < count ? plateau_end + 1 : -1;
        if ((previous >= 0 && apex_y <= intensity[previous]) ||
            (following >= 0 && apex_y <= intensity[following])) {
            i = plateau_end + 1;
            continue;
        }
        apex = (i + plateau_end) / 2;
        left = apex;
        while (left > 0 && intensity[left - 1] > 0.0 && intensity[left - 1] <= intensity[left]) --left;
        right = apex;
        while (right + 1 < count && intensity[right + 1] > 0.0 && intensity[right + 1] <= intensity[right]) ++right;

        area = 0.0;
        weighted_mz = 0.0;
        point_count = 0;
        for (point = left; point <= right; ++point) {
            if (intensity[point] > 0.0) {
                area += intensity[point];
                weighted_mz += mz[point] * intensity[point];
                ++point_count;
            }
        }
        if (area <= 0.0) {
            i = right + 1;
            continue;
        }
        center = weighted_mz / area;
        if (point_count == 1) {
            center = mz[apex];
        } else if (point_count >= 3 && apex > left && apex < right &&
                   intensity[apex - 1] > 0.0 && intensity[apex] > 0.0 && intensity[apex + 1] > 0.0) {
            double m_minus = mz[apex - 1], m_zero = mz[apex], m_plus = mz[apex + 1];
            double l_minus = log(intensity[apex - 1]), l_zero = log(intensity[apex]), l_plus = log(intensity[apex + 1]);
            double a = l_zero - l_minus, b = l_minus - l_plus, c = l_plus - l_zero;
            double denominator = 2.0 * (a * m_minus + b * m_zero + c * m_plus);
            if (denominator != 0.0) {
                double fitted = (a * m_minus * m_minus + b * m_zero * m_zero + c * m_plus * m_plus) / denominator;
                if (fitted >= (m_minus < m_plus ? m_minus : m_plus) && fitted <= (m_minus > m_plus ? m_minus : m_plus)) center = fitted;
            }
        } else if (point_count == 2) {
            center = weighted_mz / area;
        }
        {
            PyObject *item = Py_BuildValue("(dd)", center, area);
            if (item == NULL || PyList_Append(result, item) < 0) {
                Py_XDECREF(item);
                goto cleanup;
            }
            Py_DECREF(item);
        }
        i = right + 1;
    }

cleanup:
    PyMem_Free(mz);
    PyMem_Free(intensity);
    Py_DECREF(mz_sequence);
    Py_DECREF(intensity_sequence);
    if (PyErr_Occurred()) {
        Py_CLEAR(result);
    }
    return result;
}

static PyMethodDef methods[] = {
    {"centroid2d", centroid2d, METH_VARARGS, "Centroid one continuous profile scan."},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    "_centroid2d_accel",
    "ApuX C accelerator for 2D profile centroiding.",
    -1,
    methods,
};

PyMODINIT_FUNC PyInit__centroid2d_accel(void) {
    return PyModule_Create(&module);
}
