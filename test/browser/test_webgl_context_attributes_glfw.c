/*
 * Copyright 2013 The Emscripten Authors.  All rights reserved.
 * Emscripten is available under two separate licenses, the MIT license and the
 * University of Illinois/NCSA Open Source License.  Both these licenses can be
 * found in the LICENSE file.
 */

#include <GL/glew.h>
#include <GL/glfw.h>
#include <emscripten.h>

#include "test_webgl_context_attributes_common.c"

int nbSamples = 0;
int nbDepthBits = 0;
int nbStencilBits = 0;
int nbAlphaBits = 0;

int main(int argc, char *argv[]) {
    // Activate the attributes if any command line argument is given.
    bool attributesActivated = argc > 1;

    checkContextAttributesSupport();
  
    glfwInit();
  
    if (attributesActivated) {
      antiAliasingActivated = true;
      nbSamples = 4;
    }
  
    if (attributesActivated) {
      depthActivated = true;
      nbDepthBits = 16;
    }
  
    if (attributesActivated) {
      stencilActivated = true;  
      nbStencilBits = 8;
    }
  
    if (attributesActivated) {
      alphaActivated = true;  
      nbAlphaBits = 8;
    }

    glfwOpenWindowHint(GLFW_FSAA_SAMPLES, nbSamples);
    glfwOpenWindow(WINDOWS_SIZE, WINDOWS_SIZE, 8, 8, 8, nbAlphaBits, nbDepthBits, nbStencilBits, GLFW_WINDOW);
  
    glewInit();
    initGlObjects();

    draw();
  
    glfwTerminate();
  
    return 0;
}
 
